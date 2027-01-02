# src/timetable_checker/request_storage.py

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from typing import Any

from .alert_links import address_id
from .config import DATABASE_PATH
from .exceptions import AlreadyPendingError, DatabaseError, PhoneWatchLimitError
from .web_push import PushDevice

log = logging.getLogger(__name__)


# --- Watch Request Storage Class (Database Layer) ---
class RequestStorage:
    """
    Manages storage and retrieval of course watch requests using SQLite.
    Responsible for database schema initialization, adding, updating,
    and querying watch requests. Ensures thread-safe access.
    """

    # --- Database Constants ---
    WATCH_REQUESTS_TABLE = "watch_requests"
    SEAT_SNAPSHOTS_TABLE = "seat_snapshots"
    AUTH_TOKENS_TABLE = "auth_tokens"
    # Devices that get browser notifications, and the watches they get them for
    PUSH_DEVICES_TABLE = "push_devices"
    PUSH_WATCHES_TABLE = "push_watches"
    STATUS_PENDING = "pending"
    STATUS_NOTIFIED = "notified"
    STATUS_ERROR = "error"
    STATUS_CANCELLED = "cancelled"  # Using ERROR for simplicity in this refactor

    # Watches with only a phone number could be made until January 2027. They have a keyed
    # hash of the number in place of an email address, and a status of their own while
    # they wait. They are still checked and alerted by text, but nobody can sign in to
    # them, so they don't take up a number's places. No new ones are made.
    # Once no "pending_text" watch is left in a term that isn't over, all of it can be
    # removed: these names, phone_person(), everything about watches that only text
    # (text_only, must_wait, _can_text, an email of None) in timetable_client.py,
    # sms_alerts.py and sms_storage.py, and the "phone" contact in the dashboard.
    PHONE_ONLY_PREFIX = "phone:"
    STATUS_PENDING_TEXT = "pending_text"
    IS_PENDING = f"status IN ('{STATUS_PENDING}', '{STATUS_PENDING_TEXT}')"

    # Linking one more device to a watch ends the oldest link
    MAX_DEVICES_PER_WATCH = 5

    def __init__(self, db_path: str = DATABASE_PATH):
        """
        Initializes the storage manager, sets the database path, and ensures the schema exists.

        Args:
            db_path: The file path for the SQLite database.
        """
        self.db_path = db_path
        self.db_lock = threading.Lock()  # Ensures thread-safe database access
        self._init_db()
        log.info(f"RequestStorage initialized with database path: {self.db_path}")

    @staticmethod
    def _column_exists(cursor: sqlite3.Cursor, table: str, column: str) -> bool:
        """Check if a column already exists in the given table."""
        cursor.execute(f"PRAGMA table_info({table})")
        return any(row[1] == column for row in cursor.fetchall())

    def _init_db(self):
        """
        Initializes the SQLite database connection and creates the necessary table.

        Ensures the 'watch_requests' table exists with the correct schema.
        Uses a lock to ensure thread safety during initialization.
        """
        log.info(f"Initializing database at: {self.db_path}")
        # Ensure the directory for the database exists
        db_dir = os.path.dirname(self.db_path)
        if db_dir and not os.path.exists(db_dir):  # Check if db_dir is not empty string
            try:
                os.makedirs(db_dir, exist_ok=True)
                log.info(f"Created database directory: {db_dir}")
            except OSError as e:
                log.error(f"Failed to create database directory {db_dir}: {e}")
                # Decide if this is a critical failure - raising might stop the app
                # For now, just log and continue, but subsequent DB ops will fail
                return

        with self.db_lock:
            conn = None  # Ensure conn is defined for finally block
            try:
                # Use check_same_thread=False because background threads will access the DB
                conn = sqlite3.connect(
                    self.db_path, timeout=30, check_same_thread=False
                )
                cursor = conn.cursor()

                # Enable Write-Ahead Logging (WAL) mode for concurrent read/write performance
                cursor.execute("PRAGMA journal_mode=WAL;")

                # Everything below is saved together or, after a crash, not at all
                cursor.execute("BEGIN IMMEDIATE")

                cursor.execute(f"""
                    CREATE TABLE IF NOT EXISTS {self.WATCH_REQUESTS_TABLE} (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        email TEXT NOT NULL,
                        term_id TEXT NOT NULL,
                        course_code TEXT NOT NULL,
                        section_key TEXT NOT NULL,
                        section_display TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT '{self.STATUS_PENDING}',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        last_checked_at TIMESTAMP,
                        notified_at TIMESTAMP,
                        UNIQUE(email, term_id, section_key)
                    )
                """)
                cursor.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_status ON {self.WATCH_REQUESTS_TABLE}(status)"
                )
                cursor.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_term_course ON {self.WATCH_REQUESTS_TABLE}(term_id, course_code)"
                )

                # --- Migration: notification backoff tracking columns ---
                # Added after the SMTP retry-storm incident so failed notify attempts
                # back off exponentially instead of retrying every check cycle.
                # --- Migration: the number to text, and when the person agreed to it ---
                # --- Migration: when a text was sent, so that there is only one. A
                # watch can stay pending for its email after that.
                for column_def in (
                    "notify_fail_count INTEGER NOT NULL DEFAULT 0",
                    "last_notify_attempt_at TIMESTAMP",
                    "phone TEXT",
                    "phone_agreed_at TIMESTAMP",
                    "texted_at TIMESTAMP",
                ):
                    column_name = column_def.split()[0]
                    if not self._column_exists(
                        cursor, self.WATCH_REQUESTS_TABLE, column_name
                    ):
                        cursor.execute(
                            f"ALTER TABLE {self.WATCH_REQUESTS_TABLE} ADD COLUMN {column_def}"
                        )

                # --- Seat Snapshots Table ---
                cursor.execute(f"""
                    CREATE TABLE IF NOT EXISTS {self.SEAT_SNAPSHOTS_TABLE} (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        term_id TEXT NOT NULL,
                        course_code TEXT NOT NULL,
                        section_key TEXT NOT NULL,
                        open_seats INTEGER NOT NULL,
                        total_seats INTEGER NOT NULL,
                        recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_snapshots_lookup ON {self.SEAT_SNAPSHOTS_TABLE}(term_id, course_code, section_key, recorded_at)"
                )
                cursor.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_snapshots_cleanup ON {self.SEAT_SNAPSHOTS_TABLE}(recorded_at)"
                )

                # --- Migration: seat snapshot extended columns ---
                for column_def in (
                    "waitlist_size INTEGER",
                    "reserved_caps_json TEXT",
                    "attrs_json TEXT",
                ):
                    column_name = column_def.split()[0]
                    if not self._column_exists(
                        cursor, self.SEAT_SNAPSHOTS_TABLE, column_name
                    ):
                        cursor.execute(
                            f"ALTER TABLE {self.SEAT_SNAPSHOTS_TABLE} ADD COLUMN {column_def}"
                        )

                # --- Course Offerings Table ---
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS course_offerings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        term_id TEXT NOT NULL,
                        course_code TEXT NOT NULL,
                        title TEXT,
                        description TEXT,
                        credits REAL,
                        academic_group TEXT,
                        academic_career TEXT,
                        instructor TEXT,
                        combinations_json TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(term_id, course_code)
                    )
                """)
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_offerings_lookup ON course_offerings(term_id, course_code)"
                )

                # --- Auth Tokens Table ---
                cursor.execute(f"""
                    CREATE TABLE IF NOT EXISTS {self.AUTH_TOKENS_TABLE} (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        email TEXT NOT NULL,
                        token_hash TEXT NOT NULL,
                        expires_at TIMESTAMP NOT NULL,
                        used BOOLEAN NOT NULL DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_auth_email ON {self.AUTH_TOKENS_TABLE}(email)"
                )

                # --- Browser Notification Tables ---
                # The IDs of devices are never used again: a queued notification
                # must not go to another device. sent_at is when a watch was notified
                # on a device, so that this happens only once.
                cursor.execute(f"""
                    CREATE TABLE IF NOT EXISTS {self.PUSH_DEVICES_TABLE} (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        endpoint TEXT NOT NULL UNIQUE,
                        p256dh TEXT NOT NULL,
                        auth TEXT NOT NULL
                    )
                """)
                cursor.execute(f"""
                    CREATE TABLE IF NOT EXISTS {self.PUSH_WATCHES_TABLE} (
                        request_id INTEGER NOT NULL,
                        device_id INTEGER NOT NULL,
                        sent_at TIMESTAMP,
                        PRIMARY KEY (request_id, device_id)
                    )
                """)
                cursor.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_push_watches_device ON {self.PUSH_WATCHES_TABLE}(device_id)"
                )

                conn.commit()
                log.info("Database schema checked/initialized successfully.")
            except sqlite3.Error as e:
                log.error(f"Database initialization error: {e}", exc_info=True)
                # Decide if this is a critical failure. If table creation fails, we can't proceed.
                # Raising here might be appropriate in a real app startup.
                # For this example, we log and let subsequent errors occur.
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Error closing DB connection during initialization: {close_err}"
                        )

    def check_connection(self) -> bool:
        """
        Checks if a connection to the database can be established and a simple query run.
        Uses a short timeout to avoid blocking excessively.
        """
        with self.db_lock:  # Ensure thread safety
            conn = None
            start_time = time.time()
            try:
                # Use check_same_thread=False if background threads might call this
                conn = sqlite3.connect(self.db_path, timeout=5, check_same_thread=False)
                cursor = conn.cursor()
                cursor.execute("SELECT 1")  # Simple, fast query to test connectivity
                cursor.fetchone()
                duration = time.time() - start_time
                log.debug(
                    f"RequestStorage connection check successful (took {duration:.3f}s)."
                )
                return True
            except sqlite3.Error as e:
                duration = time.time() - start_time
                log.error(
                    f"RequestStorage connection check failed (after {duration:.3f}s): {e}"
                )
                return False
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Error closing DB connection during health check: {close_err}"
                        )

    @classmethod
    def phone_person(cls, phone: str) -> str:
        """What a watch with only this number has in place of an email address."""
        return f"{cls.PHONE_ONLY_PREFIX}{address_id(phone)}"

    def _has_room_for_watch(
        self,
        cursor: sqlite3.Cursor,
        phone: str,
        term_id: str,
        section_key: str,
        limit: int,
        finished_term_ids: Collection[str],
    ) -> bool:
        """
        Whether a number can be on a watch of this section. Other pending watches count
        once per section, and not at all if their term is over, as nothing ends those.
        """
        rows = cursor.execute(
            f"SELECT DISTINCT term_id, section_key FROM {self.WATCH_REQUESTS_TABLE} WHERE phone = ? AND status = '{self.STATUS_PENDING}'",
            (phone,),
        )
        others = {
            (row["term_id"], row["section_key"])
            for row in rows
            if row["term_id"] not in finished_term_ids
        } - {(term_id, section_key)}
        return len(others) < limit

    # --- Devices with browser notifications ---

    @classmethod
    def save_device(cls, cursor: sqlite3.Cursor, device: PushDevice) -> int:
        """Adds a device, or updates the keys of a known one. Returns its ID."""
        # Without the ON CONFLICT form of INSERT, which would use up an ID each time
        cursor.execute(
            f"UPDATE {cls.PUSH_DEVICES_TABLE} SET p256dh = ?, auth = ? WHERE endpoint = ?",
            (device.p256dh, device.auth, device.endpoint),
        )
        if not cursor.rowcount:
            cursor.execute(
                f"INSERT INTO {cls.PUSH_DEVICES_TABLE} (endpoint, p256dh, auth) VALUES (?, ?, ?)",
                (device.endpoint, device.p256dh, device.auth),
            )
            return cursor.lastrowid
        [device_id] = cursor.execute(
            f"SELECT id FROM {cls.PUSH_DEVICES_TABLE} WHERE endpoint = ?",
            (device.endpoint,),
        ).fetchone()
        return device_id

    @classmethod
    def link_device(
        cls, cursor: sqlite3.Cursor, device: PushDevice, request_ids: list[int]
    ):
        """
        Notifies a device about these watches. Links that it has already stay as they
        are. The caller has to make sure that the person may do that.
        """
        if not request_ids:
            return
        device_id = cls.save_device(cursor, device)
        for request_id in request_ids:
            cursor.execute(
                f"INSERT OR IGNORE INTO {cls.PUSH_WATCHES_TABLE} (request_id, device_id) VALUES (?, ?)",
                (request_id, device_id),
            )
            cls.unlink_devices(
                cursor,
                f"request_id = ? AND device_id NOT IN (SELECT device_id FROM {cls.PUSH_WATCHES_TABLE} WHERE request_id = ? ORDER BY rowid DESC LIMIT ?)",
                (request_id, request_id, cls.MAX_DEVICES_PER_WATCH),
            )

    @classmethod
    def unlink_devices(cls, cursor: sqlite3.Cursor, condition: str, params: tuple = ()):
        """
        Ends the notifications that match an SQL condition on the links, and deletes the
        devices that are left without any.
        """
        cursor.execute("PRAGMA secure_delete = ON")  # overwrites the endpoints
        cursor.execute(
            f"DELETE FROM {cls.PUSH_WATCHES_TABLE} WHERE {condition}", params
        )
        cursor.execute(
            f"DELETE FROM {cls.PUSH_DEVICES_TABLE} WHERE id NOT IN (SELECT device_id FROM {cls.PUSH_WATCHES_TABLE})"
        )

    def _notify_pending_watch(
        self, cursor: sqlite3.Cursor, request_id: int, device: PushDevice
    ) -> bool | None:
        """
        What asking for a pending watch again does for the device it is asked on. If the
        watch notified it already, and is only still pending for its email, the next
        opening does so again (True). If it is going to, nothing changes (False).

        Any other device is left out (None): the address was only typed in, and that
        must not give access to the watches it has. Signed in, people can add a device
        on the Manage page.
        """
        link = cursor.execute(
            f"SELECT sent_at, device_id FROM {self.PUSH_WATCHES_TABLE} JOIN {self.PUSH_DEVICES_TABLE} AS device ON device.id = device_id WHERE request_id = ? AND endpoint = ?",
            (request_id, device.endpoint),
        ).fetchone()
        if not link:
            return None
        self.save_device(cursor, device)
        cursor.execute(
            f"UPDATE {self.PUSH_WATCHES_TABLE} SET sent_at = NULL WHERE request_id = ? AND device_id = ?",
            (request_id, link["device_id"]),
        )
        return link["sent_at"] is not None

    # --- Adding watches ---

    def _save_watch(
        self,
        cursor: sqlite3.Cursor,
        email: str,
        phone: str | None,
        term_id: str,
        course_code: str,
        section_key: str,
        section_display: str,
        phone_limit: int | None,
        finished_term_ids: Collection[str],
        bulk: bool = False,
        device: PushDevice | None = None,
    ) -> tuple[str, int, bool]:
        """
        Adds one watch, or makes an earlier one for the same address active again.

        A number is added to a pending watch that has none, but never replaces one:
        nobody has shown that the address or the number is theirs. If the number is on
        phone_limit watches already, this one is by email only, or refused if it is part
        of a bulk request.

        A new or reactivated watch notifies the given device, and only that one. See
        _notify_pending_watch for a pending one.

        Returns a message, the request ID, and whether anything changed.
        """
        agreed_at = datetime.now(UTC).isoformat(timespec="seconds") if phone else None
        section = f"{course_code} {section_display}"
        note = ""

        existing = cursor.execute(
            f"SELECT id, status, phone FROM {self.WATCH_REQUESTS_TABLE} WHERE email = ? AND term_id = ? AND section_key = ?",
            (email, term_id, section_key),
        ).fetchone()
        is_pending = existing and existing["status"] == self.STATUS_PENDING
        uses_phone = phone and not (is_pending and existing["phone"])
        if (
            uses_phone
            and phone_limit is not None
            and not self._has_room_for_watch(
                cursor, phone, term_id, section_key, phone_limit, finished_term_ids
            )
        ):
            if bulk:
                raise PhoneWatchLimitError(phone_limit)
            phone = agreed_at = None
            watches = "watch" if phone_limit == 1 else "watches"
            note = f" This one is by email only: max {phone_limit} active {watches} with this number."
        if not existing:
            cursor.execute(
                f"INSERT INTO {self.WATCH_REQUESTS_TABLE} (email, phone, phone_agreed_at, term_id, course_code, section_key, section_display, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    email,
                    phone,
                    agreed_at,
                    term_id,
                    course_code,
                    section_key,
                    section_display,
                    self.STATUS_PENDING,
                ),
            )
            request_id = cursor.lastrowid
            if device:
                self.link_device(cursor, device, [request_id])
            return (
                f"Successfully added new watch request (ID: {request_id}) for {section}.{note}",
                request_id,
                True,
            )

        request_id = existing["id"]
        if not is_pending:
            # The earlier watch is over, and so are its failed emails and the use of any
            # number it had
            cursor.execute(
                f"UPDATE {self.WATCH_REQUESTS_TABLE} SET status = ?, notified_at = NULL, phone = ?, phone_agreed_at = ?, texted_at = NULL, notify_fail_count = 0, last_notify_attempt_at = NULL WHERE id = ?",
                (self.STATUS_PENDING, phone, agreed_at, request_id),
            )
            # Someone else may have added it with this address
            self.unlink_devices(cursor, "request_id = ?", (request_id,))
            if device:
                self.link_device(cursor, device, [request_id])
            return (
                f"Successfully reactivated your previous watch request (ID: {request_id}) for {section}.{note}",
                request_id,
                True,
            )
        notifies_again = False
        if device:
            notifies_again = self._notify_pending_watch(cursor, request_id, device)
            if notifies_again is None:
                note += " To notify this device, use the Manage page."
        if phone and not existing["phone"]:
            cursor.execute(
                f"UPDATE {self.WATCH_REQUESTS_TABLE} SET phone = ?, phone_agreed_at = ?, texted_at = NULL WHERE id = ?",
                (phone, agreed_at, request_id),
            )
            return (
                f"Your watch request (ID: {request_id}) for {section} now sends texts too.{note}",
                request_id,
                True,
            )
        if notifies_again:
            return (
                f"Your watch request (ID: {request_id}) for {section} notifies this device again.{note}",
                request_id,
                True,
            )
        message = f"You already have an active pending watch request (ID: {request_id}) for {section}.{note}"
        if phone:
            # The same answer whichever number it has
            message += " To change its number, stop texts on the Manage page first."
        return message, request_id, False

    def _save_watches(
        self,
        email: str,
        phone: str | None,
        term_id: str,
        course_code: str,
        sections: list[dict[str, str]],
        phone_limit: int | None,
        finished_term_ids: Collection[str],
        bulk: bool = False,
        device: PushDevice | None = None,
    ) -> list[tuple[str, int, bool]]:
        """
        Calls _save_watch for each section, in one transaction. If one of them is refused,
        nothing is saved.
        """
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("BEGIN IMMEDIATE")
                results = [
                    self._save_watch(
                        cursor,
                        email,
                        phone,
                        term_id,
                        course_code,
                        section["section_key"],
                        section.get("section_display", "Unknown Section"),
                        phone_limit,
                        finished_term_ids,
                        bulk,
                        device,
                    )
                    for section in sections
                ]
                conn.commit()
            except sqlite3.Error as e:
                msg = f"Database error during watch request add/update: {e}"
                log.error(f"Storage: Operation failed: {msg}", exc_info=True)
                raise DatabaseError(message=msg, original_exception=e) from e
            finally:
                if conn:
                    conn.close()  # Rolls back unless committed
        for message, _, _ in results:
            log.info(f"Storage: {message}")
        return results

    def add_or_update_request(
        self,
        email: str,
        term_id: str,
        course_code: str,
        section_key: str,
        section_display: str,
        phone: str | None = None,
        phone_limit: int | None = None,
        finished_term_ids: Collection[str] = frozenset(),
        device: PushDevice | None = None,
    ) -> tuple[str, int]:
        """
        Adds a new watch request or reactivates an existing one in storage.
        See _save_watch for what happens to an existing one.

        Args:
            email: The user's email address.
            term_id: The term ID.
            course_code: The course code.
            section_key: The unique section key.
            section_display: A user-friendly name for the section (e.g., "LEC C01").
            phone: The number to text, or None to only email them.
            phone_limit: How many pending watches can have the same number.
            finished_term_ids: Terms whose watches don't count towards that.
            device: The device that the watch is added on, to notify it too.

        Returns:
            A tuple: (str message, int request_id) on success.

        Raises:
            AlreadyPendingError: If an active pending request already exists.
            DatabaseError: If any database operation fails.
        """
        section = {"section_key": section_key, "section_display": section_display}
        [(message, request_id, changed)] = self._save_watches(
            email,
            phone,
            term_id,
            course_code,
            [section],
            phone_limit,
            finished_term_ids,
            device=device,
        )
        if not changed:
            raise AlreadyPendingError(course_code, section_display, request_id, message)
        return message, request_id

    def add_or_update_batch_requests(
        self,
        email: str,
        term_id: str,
        course_code: str,
        sections_data: list[dict[str, str]],
        phone: str | None = None,
        phone_limit: int | None = None,
        finished_term_ids: Collection[str] = frozenset(),
        device: PushDevice | None = None,
    ) -> tuple[list[str], list[int]]:
        """
        Adds or reactivates multiple watch requests in a single transaction.

        Args:
            email: User email.
            term_id: Term ID.
            course_code: Course code.
            sections_data: List of dicts, each with 'section_key' and 'section_display'.
            phone: The number to text, or None to only email them.
            phone_limit: How many pending watches can have the same number.
            finished_term_ids: Terms whose watches don't count towards that.
            device: The device that the watches are added on, to notify it too.

        Returns:
            Tuple containing:
                - List of messages, one for each section.
                - List of the request IDs that were added or changed.

        Raises:
            PhoneWatchLimitError: If not every section can have the number.
            DatabaseError: If any database operation fails.
        """
        results = self._save_watches(
            email,
            phone,
            term_id,
            course_code,
            sections_data,
            phone_limit,
            finished_term_ids,
            bulk=True,
            device=device,
        )
        return (
            [message for message, _, _ in results],
            [request_id for _, request_id, changed in results if changed],
        )

    # --- get_pending_requests ---
    def get_pending_requests(self) -> list[dict[str, Any]]:
        """
        Retrieves all pending watch requests from storage.

        Returns:
            A list of dictionaries, each representing a pending watch request. 'email'
            is None if there is only a number, and 'phone' if there is only an address.
            Returns an empty list on database error.
        """
        pending_requests: list[dict[str, Any]] = []
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row  # Access columns by name
                cursor = conn.cursor()
                cursor.execute(
                    f"""SELECT id, CASE status WHEN ? THEN email END AS email, phone,
                               term_id, course_code, section_key, section_display,
                               notify_fail_count, last_notify_attempt_at, texted_at
                        FROM {self.WATCH_REQUESTS_TABLE} WHERE {self.IS_PENDING}""",
                    (self.STATUS_PENDING,),
                )
                pending_requests = [dict(row) for row in cursor.fetchall()]
                conn.close()
                log.debug(
                    f"Storage: Retrieved {len(pending_requests)} pending requests."
                )
            except sqlite3.Error as e:
                # Log error but return empty list to allow check loop to continue gracefully
                log.error(
                    f"Storage: Error fetching pending requests: {e}", exc_info=True
                )
                pending_requests = []  # Ensure empty list on error
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Storage: Error closing database connection after fetching pending: {close_err}"
                        )

        return pending_requests

    def get_actively_tracked_courses(self, days: int = 14) -> list[dict[str, str]]:
        """
        Retrieves unique (term_id, course_code) pairs that have had ANY watch request
        (pending, notified, etc.) created or updated within the last N days.
        This provides a broader list of courses to continuously track for charts.

        Returns:
            A list of dicts with 'term_id' and 'course_code'.
        """
        tracked_courses: list[dict[str, str]] = []
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(
                    f"""SELECT DISTINCT term_id, course_code
                        FROM {self.WATCH_REQUESTS_TABLE}
                        WHERE {self.IS_PENDING} OR
                              created_at >= datetime('now', ?) OR
                              notified_at >= datetime('now', ?)""",
                    (f"-{days} days", f"-{days} days"),
                )
                tracked_courses = [dict(row) for row in cursor.fetchall()]
                conn.close()
            except sqlite3.Error as e:
                log.error(
                    f"Storage: Error fetching actively tracked courses: {e}",
                    exc_info=True,
                )
                tracked_courses = []
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass

        return tracked_courses

    # --- update_request_statuses ---
    def update_request_statuses(
        self, notified_ids: list[int], error_ids: list[int], checked_ids: list[int]
    ):
        """
        Updates the status and timestamp(s) for lists of requests in storage.

        Args:
            notified_ids: List of request IDs that were successfully notified.
            error_ids: List of request IDs for which the section was not found (mark as error).
            checked_ids: List of all pending request IDs that were processed during the check cycle
                         (used to update last_checked_at for those remaining pending).
        """
        if not notified_ids and not error_ids and not checked_ids:
            log.debug("Storage: No requests to update statuses for.")
            return

        log.debug(
            f"Storage: Preparing to update statuses. Notified: {len(notified_ids)}, Error: {len(error_ids)}, Checked: {len(checked_ids)}"
        )

        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                cursor = conn.cursor()
                now_iso = datetime.now(
                    UTC
                ).isoformat()  # Consistent timestamp for the batch

                # Use transactions for atomicity
                cursor.execute("BEGIN TRANSACTION")

                # Update status for successfully notified requests
                if notified_ids:
                    unique_notified_ids = list(set(notified_ids))
                    log.info(
                        f"Storage: Updating status to '{self.STATUS_NOTIFIED}' for IDs: {unique_notified_ids}"
                    )
                    placeholders = ",".join("?" * len(unique_notified_ids))
                    cursor.execute(
                        f"UPDATE {self.WATCH_REQUESTS_TABLE} SET status = ?, notified_at = ?, last_checked_at = ? WHERE id IN ({placeholders})",
                        (self.STATUS_NOTIFIED, now_iso, now_iso, *unique_notified_ids),
                    )

                # Update status for requests where the section disappeared (Error status)
                if error_ids:
                    unique_error_ids = list(set(error_ids))
                    log.info(
                        f"Storage: Updating status to '{self.STATUS_ERROR}' for IDs: {unique_error_ids}"
                    )
                    placeholders = ",".join("?" * len(unique_error_ids))
                    cursor.execute(
                        f"UPDATE {self.WATCH_REQUESTS_TABLE} SET status = ?, last_checked_at = ? WHERE id IN ({placeholders})",
                        (self.STATUS_ERROR, now_iso, *unique_error_ids),
                    )

                # Update 'last_checked_at' for pending requests that were checked but not notified/errored
                processed_ids = set(notified_ids) | set(error_ids)
                # Ensure checked_ids contains only integers
                valid_checked_ids = [id_ for id_ in checked_ids if isinstance(id_, int)]
                remaining_checked_ids = [
                    id_ for id_ in valid_checked_ids if id_ not in processed_ids
                ]

                if remaining_checked_ids:
                    log.debug(
                        f"Storage: Updating last_checked_at for {len(remaining_checked_ids)} still-pending requests."
                    )
                    placeholders = ",".join("?" * len(remaining_checked_ids))
                    # Double-check they are still pending before updating last_checked_at
                    cursor.execute(
                        f"UPDATE {self.WATCH_REQUESTS_TABLE} SET last_checked_at = ? WHERE id IN ({placeholders}) AND {self.IS_PENDING}",
                        (now_iso, *remaining_checked_ids),
                    )

                conn.commit()  # Commit the transaction
                log.info("Storage: Status updates committed.")

            except sqlite3.Error as e:
                log.error(
                    f"Storage: Database error updating watch request statuses: {e}",
                    exc_info=True,
                )
                if conn:
                    try:
                        conn.rollback()  # Rollback transaction on error
                        log.warning("Storage: Status update transaction rolled back.")
                    except sqlite3.Error as rb_err:
                        log.error(
                            f"Storage: Error during rollback on update failure: {rb_err}"
                        )
                # Consider if this should raise DatabaseError - depends if caller needs to know
                # For background task, logging might be sufficient. Let's log for now.
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Storage: Error closing database connection after status update: {close_err}"
                        )

    def record_notify_attempt(self, req_id: int, success: bool):
        """
        Records the outcome of a notification send attempt for backoff purposes.
        On failure, increments notify_fail_count so the next attempt is delayed
        further (see NOTIFY_BACKOFF_* in config). On success, resets the counter
        (harmless since the row is about to transition out of 'pending' anyway).
        """
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                cursor = conn.cursor()
                now_iso = datetime.now(UTC).isoformat()
                if success:
                    cursor.execute(
                        f"""UPDATE {self.WATCH_REQUESTS_TABLE}
                            SET notify_fail_count = 0, last_notify_attempt_at = ?
                            WHERE id = ?""",
                        (now_iso, req_id),
                    )
                else:
                    cursor.execute(
                        f"""UPDATE {self.WATCH_REQUESTS_TABLE}
                            SET notify_fail_count = notify_fail_count + 1, last_notify_attempt_at = ?
                            WHERE id = ?""",
                        (now_iso, req_id),
                    )
                conn.commit()
            except sqlite3.Error as e:
                log.error(
                    f"Storage: Error recording notify attempt for request {req_id}: {e}"
                )
                if conn:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Storage: Error closing connection after recording notify attempt: {close_err}"
                        )

    def get_pending_ids(self, request_ids: list[int]) -> set[int]:
        """
        Returns which of the given requests are still pending.

        Raises:
            DatabaseError: If the database can't be read.
        """
        if not request_ids:
            return set()
        placeholders = ",".join("?" * len(request_ids))
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                rows = conn.execute(
                    f"SELECT id FROM {self.WATCH_REQUESTS_TABLE} WHERE status = ? AND id IN ({placeholders})",
                    (self.STATUS_PENDING, *request_ids),
                ).fetchall()
                return {row[0] for row in rows}
            except sqlite3.Error as e:
                raise DatabaseError(
                    f"Could not check pending requests: {e}", original_exception=e
                ) from e
            finally:
                if conn:
                    conn.close()

    # --- Seat Snapshot Methods ---

    def record_seat_snapshots_batch(self, snapshots: list[dict[str, Any]]) -> int:
        """
        Records a batch of seat availability snapshots, skipping any where
        the seat count hasn't changed since the last recorded snapshot for that section.

        Args:
            snapshots: List of dicts, each with keys:
                       term_id, course_code, section_key, open_seats, total_seats

        Returns:
            Number of new snapshot rows actually inserted.
        """
        if not snapshots:
            return 0

        inserted_count = 0
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("BEGIN TRANSACTION")

                for snap in snapshots:
                    term_id = snap.get("term_id")
                    course_code = snap.get("course_code")
                    section_key = snap.get("section_key")
                    open_seats = snap.get("open_seats")
                    total_seats = snap.get("total_seats")

                    if (
                        term_id is None
                        or course_code is None
                        or section_key is None
                        or open_seats is None
                        or total_seats is None
                    ):
                        continue

                    # Deduplication & Heartbeat
                    cursor.execute(
                        f"""SELECT open_seats, total_seats, recorded_at FROM {self.SEAT_SNAPSHOTS_TABLE}
                            WHERE term_id = ? AND course_code = ? AND section_key = ?
                            ORDER BY recorded_at DESC LIMIT 1""",
                        (term_id, course_code, section_key),
                    )
                    last_row = cursor.fetchone()

                    if (
                        last_row
                        and last_row["open_seats"] == open_seats
                        and last_row["total_seats"] == total_seats
                    ):
                        # Values are identical. Check if it's been > 1 hour (heartbeat)
                        try:
                            # Parse 'YYYY-MM-DD HH:MM:SS' UTC format
                            last_recorded = datetime.strptime(
                                last_row["recorded_at"], "%Y-%m-%d %H:%M:%S"
                            )
                            last_recorded = last_recorded.replace(tzinfo=UTC)
                            if (
                                datetime.now(UTC) - last_recorded
                            ).total_seconds() < 3600:
                                continue  # No change and less than 1 hour elapsed, skip
                        except ValueError:
                            pass  # Fallback: if parsing fails, we might insert an extra point, which is safe

                    cursor.execute(
                        f"""INSERT INTO {self.SEAT_SNAPSHOTS_TABLE}
                            (term_id, course_code, section_key, open_seats, total_seats,
                             waitlist_size, reserved_caps_json, attrs_json)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            term_id,
                            course_code,
                            section_key,
                            open_seats,
                            total_seats,
                            snap.get("waitlist_size"),
                            snap.get("reserved_caps_json"),
                            snap.get("attrs_json"),
                        ),
                    )
                    inserted_count += 1

                conn.commit()
                if inserted_count > 0:
                    log.info(
                        f"Storage: Recorded {inserted_count} new seat snapshots (out of {len(snapshots)} candidates)."
                    )
                else:
                    log.debug(
                        f"Storage: No new seat snapshots to record ({len(snapshots)} candidates checked, all unchanged)."
                    )
                return inserted_count

            except sqlite3.Error as e:
                log.error(
                    f"Storage: Error recording seat snapshots batch: {e}", exc_info=True
                )
                if conn:
                    try:
                        conn.rollback()
                    except sqlite3.Error as rb_err:
                        log.error(
                            f"Storage: Error during rollback on snapshot batch: {rb_err}"
                        )
                return 0
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Storage: Error closing connection after snapshot batch: {close_err}"
                        )

    def get_section_history(
        self, term_id: str, course_code: str, section_key: str, hours: int = 72
    ) -> list[dict[str, Any]]:
        """
        Returns seat snapshots for a specific section within a time window.
        Limits to ~500 data points by downsampling if needed.
        Also prepends the last state immediately before the time window so the chart shows accurate
        continuous state even if no new snapshots were recorded within the window.

        Args:
            term_id: Term ID.
            course_code: Course code.
            section_key: Section key.
            hours: Number of hours to look back (default 72).

        Returns:
            List of dicts with keys: open_seats, total_seats, recorded_at
        """
        results: list[dict[str, Any]] = []
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()

                window_start_modifier = f"-{hours} hours"

                # 1. Fetch the most recent snapshot BEFORE the window (to show continuous
                # state if unchanged), relabelled to the window start. Only do this when
                # that snapshot is recent enough (within 2 hours of the window start):
                # snapshots are heartbeat-recorded at least hourly while a section is
                # monitored, so an older prior snapshot means monitoring had a gap and
                # the seat state at the window boundary is unknown. Carrying a stale
                # value forward fabricates a data point whose timestamp shifts with the
                # selected range.
                cursor.execute(
                    f"""SELECT open_seats, total_seats, waitlist_size, datetime('now', ?) as recorded_at
                        FROM {self.SEAT_SNAPSHOTS_TABLE}
                        WHERE term_id = ? AND course_code = ? AND section_key = ?
                        AND recorded_at < datetime('now', ?)
                        AND recorded_at >= datetime('now', ?, '-2 hours')
                        ORDER BY recorded_at DESC LIMIT 1""",
                    (
                        window_start_modifier,
                        term_id,
                        course_code,
                        section_key,
                        window_start_modifier,
                        window_start_modifier,
                    ),
                )
                prior_row = cursor.fetchone()
                if prior_row:
                    results.append(dict(prior_row))

                # 2. First count total rows in the window
                cursor.execute(
                    f"""SELECT COUNT(*) as cnt FROM {self.SEAT_SNAPSHOTS_TABLE}
                        WHERE term_id = ? AND course_code = ? AND section_key = ?
                        AND recorded_at >= datetime('now', ?)""",
                    (term_id, course_code, section_key, window_start_modifier),
                )
                count_row = cursor.fetchone()
                total_count = count_row["cnt"] if count_row else 0

                max_points = 500
                if total_count > max_points and total_count > 0:
                    # Downsample: select every Nth row using rowid modulus.
                    # Ceiling division so step >= 2 whenever count > max_points
                    # (with floor, 501-999 rows gave step=1 and `rn % 1 = 1`
                    # matched nothing, returning only the last row).
                    step = -(-total_count // max_points)
                    cursor.execute(
                        f"""SELECT open_seats, total_seats, waitlist_size, recorded_at FROM (
                                SELECT *, ROW_NUMBER() OVER (ORDER BY recorded_at) as rn
                                FROM {self.SEAT_SNAPSHOTS_TABLE}
                                WHERE term_id = ? AND course_code = ? AND section_key = ?
                                AND recorded_at >= datetime('now', ?)
                            ) WHERE rn % ? = 1 OR rn = (SELECT MAX(rn) FROM (
                                SELECT ROW_NUMBER() OVER (ORDER BY recorded_at) as rn
                                FROM {self.SEAT_SNAPSHOTS_TABLE}
                                WHERE term_id = ? AND course_code = ? AND section_key = ?
                                AND recorded_at >= datetime('now', ?)
                            ))
                            ORDER BY recorded_at ASC""",
                        (
                            term_id,
                            course_code,
                            section_key,
                            window_start_modifier,
                            step,
                            term_id,
                            course_code,
                            section_key,
                            window_start_modifier,
                        ),
                    )
                elif total_count > 0:
                    cursor.execute(
                        f"""SELECT open_seats, total_seats, waitlist_size, recorded_at
                            FROM {self.SEAT_SNAPSHOTS_TABLE}
                            WHERE term_id = ? AND course_code = ? AND section_key = ?
                            AND recorded_at >= datetime('now', ?)
                            ORDER BY recorded_at ASC""",
                        (term_id, course_code, section_key, window_start_modifier),
                    )

                if total_count > 0:
                    results.extend([dict(row) for row in cursor.fetchall()])

                log.debug(
                    f"Storage: Retrieved {len(results)} history points for {course_code}/{section_key} (last {hours}h)."
                )
            except sqlite3.Error as e:
                log.error(
                    f"Storage: Error fetching section history: {e}", exc_info=True
                )
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Storage: Error closing connection after history fetch: {close_err}"
                        )
        return results

    def get_section_stats(
        self, term_id: str, course_code: str, section_key: str, hours: int = 72
    ) -> dict[str, Any]:
        """
        Returns aggregated statistics for a section over a time window.

        Returns:
            Dict with keys: total_snapshots, times_opened, max_open_seats, last_opened_at
        """
        stats: dict[str, Any] = {
            "total_snapshots": 0,
            "times_opened": 0,
            "max_open_seats": 0,
            "last_opened_at": None,
            "last_waitlist_size": None,
        }
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()

                # Basic aggregates
                cursor.execute(
                    f"""SELECT
                            COUNT(*) as total_snapshots,
                            MAX(open_seats) as max_open_seats
                        FROM {self.SEAT_SNAPSHOTS_TABLE}
                        WHERE term_id = ? AND course_code = ? AND section_key = ?
                        AND recorded_at >= datetime('now', ?)""",
                    (term_id, course_code, section_key, f"-{hours} hours"),
                )
                row = cursor.fetchone()
                if row:
                    stats["total_snapshots"] = row["total_snapshots"] or 0
                    stats["max_open_seats"] = row["max_open_seats"] or 0

                # Count transitions from 0 -> >0 (times_opened)
                # Get all snapshots in order and count transitions
                cursor.execute(
                    f"""SELECT open_seats, recorded_at FROM {self.SEAT_SNAPSHOTS_TABLE}
                        WHERE term_id = ? AND course_code = ? AND section_key = ?
                        AND recorded_at >= datetime('now', ?)
                        ORDER BY recorded_at ASC""",
                    (term_id, course_code, section_key, f"-{hours} hours"),
                )
                all_snaps = cursor.fetchall()
                times_opened = 0
                last_opened_at = None
                prev_open = None
                for snap in all_snaps:
                    current_open = snap["open_seats"]
                    if prev_open is not None and prev_open == 0 and current_open > 0:
                        times_opened += 1
                        last_opened_at = snap["recorded_at"]
                    elif prev_open is None and current_open > 0:
                        # First snapshot shows open seats
                        last_opened_at = snap["recorded_at"]
                    prev_open = current_open
                stats["times_opened"] = times_opened
                stats["last_opened_at"] = last_opened_at

                # Latest waitlist size
                cursor.execute(
                    f"""SELECT waitlist_size FROM {self.SEAT_SNAPSHOTS_TABLE}
                        WHERE term_id = ? AND course_code = ? AND section_key = ?
                        AND recorded_at >= datetime('now', ?)
                        AND waitlist_size IS NOT NULL
                        ORDER BY recorded_at DESC LIMIT 1""",
                    (term_id, course_code, section_key, f"-{hours} hours"),
                )
                wl_row = cursor.fetchone()
                if wl_row:
                    stats["last_waitlist_size"] = wl_row["waitlist_size"]

            except sqlite3.Error as e:
                log.error(f"Storage: Error computing section stats: {e}", exc_info=True)
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Storage: Error closing connection after section stats: {close_err}"
                        )
        return stats

    def get_course_request_stats(
        self, term_id: str, course_code: str
    ) -> dict[str, Any]:
        """
        Returns watch request statistics for a course.

        Returns:
            Dict with keys: total_requests, active_requests, requests_last_24h,
                             requests_last_7d, most_watched_sections
        """
        stats: dict[str, Any] = {
            "total_requests": 0,
            "active_requests": 0,
            "requests_last_24h": 0,
            "requests_last_7d": 0,
            "most_watched_sections": [],
        }
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()

                # Total requests for this course
                cursor.execute(
                    f"SELECT COUNT(*) as cnt FROM {self.WATCH_REQUESTS_TABLE} WHERE term_id = ? AND course_code = ?",
                    (term_id, course_code),
                )
                row = cursor.fetchone()
                stats["total_requests"] = row["cnt"] if row else 0

                # Active (pending) requests
                cursor.execute(
                    f"SELECT COUNT(*) as cnt FROM {self.WATCH_REQUESTS_TABLE} WHERE term_id = ? AND course_code = ? AND {self.IS_PENDING}",
                    (term_id, course_code),
                )
                row = cursor.fetchone()
                stats["active_requests"] = row["cnt"] if row else 0

                # Requests in last 24 hours
                cursor.execute(
                    f"SELECT COUNT(*) as cnt FROM {self.WATCH_REQUESTS_TABLE} WHERE term_id = ? AND course_code = ? AND created_at >= datetime('now', '-24 hours')",
                    (term_id, course_code),
                )
                row = cursor.fetchone()
                stats["requests_last_24h"] = row["cnt"] if row else 0

                # Requests in last 7 days
                cursor.execute(
                    f"SELECT COUNT(*) as cnt FROM {self.WATCH_REQUESTS_TABLE} WHERE term_id = ? AND course_code = ? AND created_at >= datetime('now', '-7 days')",
                    (term_id, course_code),
                )
                row = cursor.fetchone()
                stats["requests_last_7d"] = row["cnt"] if row else 0

                # Most watched sections (top 5 by request count)
                cursor.execute(
                    f"""SELECT section_key, section_display, COUNT(*) as request_count
                        FROM {self.WATCH_REQUESTS_TABLE}
                        WHERE term_id = ? AND course_code = ?
                        GROUP BY section_key
                        ORDER BY request_count DESC
                        LIMIT 5""",
                    (term_id, course_code),
                )
                stats["most_watched_sections"] = [
                    {
                        "section_key": r["section_key"],
                        "section_display": r["section_display"],
                        "request_count": r["request_count"],
                    }
                    for r in cursor.fetchall()
                ]

            except sqlite3.Error as e:
                log.error(
                    f"Storage: Error computing course request stats: {e}", exc_info=True
                )
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Storage: Error closing connection after course request stats: {close_err}"
                        )
        return stats

    def get_course_sections_with_history(
        self, term_id: str, course_code: str, hours: int = 72
    ) -> dict[str, dict[str, Any]]:
        """
        Returns history and stats for all sections of a course that have snapshot data.

        Returns:
            Dict mapping section_key to {history: [...], stats: {...}}
        """
        result: dict[str, dict[str, Any]] = {}
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()

                # Get distinct section keys for this course that have snapshots
                cursor.execute(
                    f"""SELECT DISTINCT section_key FROM {self.SEAT_SNAPSHOTS_TABLE}
                        WHERE term_id = ? AND course_code = ?
                        AND recorded_at >= datetime('now', ?)""",
                    (term_id, course_code, f"-{hours} hours"),
                )
                section_keys = [row["section_key"] for row in cursor.fetchall()]

            except sqlite3.Error as e:
                log.error(
                    f"Storage: Error fetching section keys for course history: {e}",
                    exc_info=True,
                )
                return result
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Storage: Error closing connection after section keys fetch: {close_err}"
                        )

        # Fetch history and stats per section (releases lock between calls)
        for section_key in section_keys:
            result[section_key] = {
                "history": self.get_section_history(
                    term_id, course_code, section_key, hours
                ),
                "stats": self.get_section_stats(
                    term_id, course_code, section_key, hours
                ),
            }

        return result

    def cleanup_old_snapshots(self, days: int = 30) -> int:
        """
        Purges seat snapshots older than the specified number of days.

        Args:
            days: Number of days to retain. Snapshots older than this are deleted.

        Returns:
            Number of rows deleted.
        """
        deleted_count = 0
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                cursor = conn.cursor()
                cursor.execute(
                    f"DELETE FROM {self.SEAT_SNAPSHOTS_TABLE} WHERE recorded_at < datetime('now', ?)",
                    (f"-{days} days",),
                )
                deleted_count = cursor.rowcount
                conn.commit()
                if deleted_count > 0:
                    log.info(
                        f"Storage: Cleaned up {deleted_count} seat snapshots older than {days} days."
                    )
                else:
                    log.debug(
                        f"Storage: No seat snapshots to clean up (threshold: {days} days)."
                    )
            except sqlite3.Error as e:
                log.error(
                    f"Storage: Error cleaning up old snapshots: {e}", exc_info=True
                )
                if conn:
                    try:
                        conn.rollback()
                    except sqlite3.Error as rb_err:
                        log.error(
                            f"Storage: Error during rollback on snapshot cleanup: {rb_err}"
                        )
            finally:
                if conn:
                    try:
                        conn.close()
                    except sqlite3.Error as close_err:
                        log.error(
                            f"Storage: Error closing connection after snapshot cleanup: {close_err}"
                        )
        return deleted_count

    # --- Authentication Methods ---

    def create_auth_token(
        self, email: str, raw_token: str, expires_in_minutes: int
    ) -> bool:
        """Stores a hashed auth token for a given email."""
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        expires_at = datetime.now(UTC) + timedelta(minutes=expires_in_minutes)

        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.execute(
                    f"INSERT INTO {self.AUTH_TOKENS_TABLE} (email, token_hash, expires_at) VALUES (?, ?, ?)",
                    (email.lower(), token_hash, expires_at.isoformat()),
                )
                conn.commit()
                return True
            except sqlite3.Error as e:
                log.error(f"Storage: Error creating auth token: {e}")
                return False
            finally:
                if conn:
                    conn.close()

    def verify_auth_token(self, email: str, raw_token: str) -> bool:
        """Verifies an auth token and marks it as used if valid."""
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now_iso = datetime.now(UTC).isoformat()

        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()

                # Find valid, unused token
                cursor.execute(
                    f"""SELECT id FROM {self.AUTH_TOKENS_TABLE}
                        WHERE email = ? AND token_hash = ? AND used = 0 AND expires_at > ?
                        ORDER BY created_at DESC LIMIT 1""",
                    (email.lower(), token_hash, now_iso),
                )
                row = cursor.fetchone()

                if row:
                    # Mark as used
                    cursor.execute(
                        f"UPDATE {self.AUTH_TOKENS_TABLE} SET used = 1 WHERE id = ?",
                        (row["id"],),
                    )
                    conn.commit()
                    return True
                return False
            except sqlite3.Error as e:
                log.error(f"Storage: Error verifying auth token: {e}")
                return False
            finally:
                if conn:
                    conn.close()

    # --- User Dashboard Methods ---

    def get_requests_by_email(self, email: str) -> list[dict[str, Any]]:
        """
        Retrieves all watch requests for a specific email. 'phone_digits' has the last
        digits of the number a pending one also texts.
        """
        requests = []
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(
                    f"""SELECT id, term_id, course_code, section_key, section_display,
                               status, created_at, notified_at,
                               CASE status WHEN ? THEN substr(phone, -2) END AS phone_digits
                        FROM {self.WATCH_REQUESTS_TABLE}
                        WHERE email = ?
                        ORDER BY created_at DESC""",
                    (self.STATUS_PENDING, email.lower()),
                )
                requests = [dict(row) for row in cursor.fetchall()]
            except sqlite3.Error as e:
                log.error(f"Storage: Error fetching requests for email {email}: {e}")
            finally:
                if conn:
                    conn.close()
        return requests

    def cancel_request(self, email: str, request_id: int) -> bool:
        """Cancels a specific request belonging to the given email."""
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                cursor = conn.cursor()
                cursor.execute(
                    f"UPDATE {self.WATCH_REQUESTS_TABLE} SET status = ?, phone = NULL, phone_agreed_at = NULL WHERE id = ? AND email = ?",
                    (self.STATUS_CANCELLED, request_id, email.lower()),
                )
                is_cancelled = cursor.rowcount > 0
                if is_cancelled:
                    self.unlink_devices(cursor, "request_id = ?", (request_id,))
                conn.commit()
                return is_cancelled
            except sqlite3.Error as e:
                log.error(f"Storage: Error cancelling request {request_id}: {e}")
                return False
            finally:
                if conn:
                    conn.close()

    def remove_phones(self, email: str):
        """
        Deletes the number from every watch of the given email, which then only emails.

        Raises:
            DatabaseError: If the change could not be saved.
        """
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                conn.execute("PRAGMA secure_delete = ON")  # overwrites the number
                conn.execute(
                    f"UPDATE {self.WATCH_REQUESTS_TABLE} SET phone = NULL, phone_agreed_at = NULL WHERE email = ? AND phone IS NOT NULL",
                    (email.lower(),),
                )
                conn.commit()
            except sqlite3.Error as e:
                log.error(f"Storage: Error removing phone numbers: {e}")
                raise DatabaseError(
                    f"Could not remove phone numbers: {e}", original_exception=e
                ) from e
            finally:
                if conn:
                    conn.close()

    def stop_pending_watches(self, is_match: Callable[[str], bool]) -> int:
        """
        Cancels every pending watch whose email address satisfies is_match.
        Watches that were already notified, cancelled or in error are left as they are,
        but notifications that are still on their way are stopped for them too.

        Returns:
            The number of watches cancelled.

        Raises:
            DatabaseError: If the change could not be saved.
        """
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                cursor = conn.cursor()
                cursor.execute(
                    f"SELECT DISTINCT email FROM {self.WATCH_REQUESTS_TABLE} WHERE status = ? OR id IN (SELECT request_id FROM {self.PUSH_WATCHES_TABLE})",
                    (self.STATUS_PENDING,),
                )
                # More than one only if an address was stored with different capitals
                emails = [row[0] for row in cursor.fetchall() if is_match(row[0])]
                stopped = 0
                for email in emails:
                    cursor.execute(
                        f"UPDATE {self.WATCH_REQUESTS_TABLE} SET status = ?, phone = NULL, phone_agreed_at = NULL WHERE email = ? AND status = ?",
                        (self.STATUS_CANCELLED, email, self.STATUS_PENDING),
                    )
                    stopped += cursor.rowcount
                    self.unlink_devices(
                        cursor,
                        f"request_id IN (SELECT id FROM {self.WATCH_REQUESTS_TABLE} WHERE email = ?)",
                        (email,),
                    )
                conn.commit()
                return stopped
            except sqlite3.Error as e:
                log.error(f"Storage: Error stopping pending watches: {e}")
                raise DatabaseError(
                    f"Could not stop pending watches: {e}", original_exception=e
                ) from e
            finally:
                if conn:
                    conn.close()

    # --- Course Offerings Methods ---

    def upsert_course_offering(
        self, term_id: str, course_code: str, offering: dict[str, Any]
    ) -> None:
        """Insert or update a course offering cache entry."""
        with self.db_lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, check_same_thread=False)
                cursor = conn.cursor()
                cursor.execute(
                    """INSERT INTO course_offerings
                        (term_id, course_code, title, description, credits,
                         academic_group, academic_career, instructor, combinations_json, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(term_id, course_code) DO UPDATE SET
                            title=excluded.title,
                            description=excluded.description,
                            credits=excluded.credits,
                            academic_group=excluded.academic_group,
                            academic_career=excluded.academic_career,
                            instructor=excluded.instructor,
                            combinations_json=excluded.combinations_json,
                            updated_at=CURRENT_TIMESTAMP""",
                    (
                        term_id,
                        course_code,
                        offering.get("title"),
                        offering.get("description"),
                        offering.get("credits"),
                        offering.get("academic_group"),
                        offering.get("academic_career"),
                        offering.get("instructor"),
                        json.dumps(offering.get("combinations", [])),
                    ),
                )
                conn.commit()
            except sqlite3.Error as e:
                log.error(
                    f"Storage: Error upserting course offering for {term_id}/{course_code}: {e}"
                )
            finally:
                if conn:
                    conn.close()
