# src/timetable_checker/push_storage.py
"""
Which devices get a browser notification for which watches.

RequestStorage has the tables. It links a device to a watch that is added on it, and ends
the links when a watch is cancelled or starts over. This is the part for sending and for
the Manage page.
"""

import sqlite3
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from .request_storage import RequestStorage
from .web_push import PushDevice

# A watch is over once its email is sent, and the notification can take a bit longer
KEEP_AFTER_ALERT = timedelta(hours=1)

WATCHES = RequestStorage.WATCH_REQUESTS_TABLE
DEVICES = RequestStorage.PUSH_DEVICES_TABLE
LINKS = RequestStorage.PUSH_WATCHES_TABLE
PENDING = RequestStorage.STATUS_PENDING
CANCELLED = RequestStorage.STATUS_CANCELLED


def _marks(values: Collection[int]) -> str:
    return ",".join("?" * len(values))


class PushStorage:
    """Expects RequestStorage to have set up the database."""

    def __init__(self, db_path: str):
        self._db_path = db_path

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Cursor]:
        """A transaction that no other thread or process can write during."""
        conn = sqlite3.connect(self._db_path, timeout=5, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            yield conn.cursor()
            conn.execute("COMMIT")
        finally:
            conn.close()  # rolls back unless committed

    # --- Sending ---

    def waiting(self) -> dict[int, list[int]]:
        """The devices that still get a notification, for each pending watch."""
        with self._transaction() as cursor:
            rows = cursor.execute(
                f"SELECT request_id, device_id FROM {LINKS} "
                f"JOIN {WATCHES} AS watch ON watch.id = request_id "
                "WHERE sent_at IS NULL AND status = ?",
                (PENDING,),
            )
            devices: dict[int, list[int]] = {}
            for row in rows:
                devices.setdefault(row["request_id"], []).append(row["device_id"])
            return devices

    def reserve(
        self, device_id: int, request_ids: Collection[int]
    ) -> tuple[PushDevice, set[int]] | None:
        """
        Marks the watches as notified on this device before it happens, so that neither
        another sender nor a restart can repeat it. Returns the device and the watches
        that it is for, or None if none of them needs it any more.
        """
        with self._transaction() as cursor:
            device = cursor.execute(
                f"SELECT endpoint, p256dh, auth FROM {DEVICES} WHERE id = ?",
                (device_id,),
            ).fetchone()
            # The watch can be over by now: its email doesn't wait for this
            wanted = {
                row["request_id"]
                for row in cursor.execute(
                    f"SELECT request_id FROM {LINKS} "
                    f"JOIN {WATCHES} AS watch ON watch.id = request_id "
                    "WHERE device_id = ? AND sent_at IS NULL AND status != ? "
                    f"AND request_id IN ({_marks(request_ids)})",
                    (device_id, CANCELLED, *request_ids),
                )
            }
            if not device or not wanted:
                return None
            cursor.execute(
                f"UPDATE {LINKS} SET sent_at = ? "
                f"WHERE device_id = ? AND request_id IN ({_marks(wanted)})",
                (datetime.now(UTC).isoformat(), device_id, *wanted),
            )
            return PushDevice(**device), wanted

    def release(self, device_id: int, request_ids: Collection[int]):
        """Undoes reserve() for a notification that was certainly not sent."""
        with self._transaction() as cursor:
            cursor.execute(
                f"UPDATE {LINKS} SET sent_at = NULL "
                f"WHERE device_id = ? AND request_id IN ({_marks(request_ids)})",
                (device_id, *request_ids),
            )

    def remove_device(self, device_id: int):
        with self._transaction() as cursor:
            RequestStorage.unlink_devices(cursor, "device_id = ?", (device_id,))

    def clean_up(self):
        """Deletes what was kept for watches that are over."""
        before = (datetime.now(UTC) - KEEP_AFTER_ALERT).isoformat()
        with self._transaction() as cursor:
            RequestStorage.unlink_devices(
                cursor,
                f"request_id NOT IN (SELECT id FROM {WATCHES} WHERE status = ? "
                "OR COALESCE(notified_at, last_checked_at) >= ?)",
                (PENDING, before),
            )

    # --- The Manage page ---

    def _watches_on(
        self, cursor: sqlite3.Cursor, email: str, endpoint: str
    ) -> list[int]:
        rows = cursor.execute(
            f"SELECT watch.id FROM {WATCHES} AS watch "
            f"JOIN {LINKS} ON request_id = watch.id "
            f"JOIN {DEVICES} AS device ON device.id = device_id "
            "WHERE email = ? AND status = ? AND endpoint = ? ORDER BY watch.id",
            (email, PENDING, endpoint),
        )
        return [row["id"] for row in rows]

    def watches_on(self, email: str, device: PushDevice) -> list[int]:
        """The pending watches of an address that notify this device."""
        with self._transaction() as cursor:
            return self._watches_on(cursor, email, device.endpoint)

    def turn_on(self, email: str, device: PushDevice) -> list[int]:
        """Links the device to all pending watches of an address, and returns them."""
        with self._transaction() as cursor:
            rows = cursor.execute(
                f"SELECT id FROM {WATCHES} WHERE email = ? AND status = ?",
                (email, PENDING),
            )
            RequestStorage.link_device(cursor, device, [row["id"] for row in rows])
            return self._watches_on(cursor, email, device.endpoint)

    def turn_off(self, email: str, device: PushDevice):
        """Ends the links of the device to an address. It can have others."""
        with self._transaction() as cursor:
            RequestStorage.unlink_devices(
                cursor,
                f"device_id = (SELECT id FROM {DEVICES} WHERE endpoint = ?) "
                f"AND request_id IN (SELECT id FROM {WATCHES} WHERE email = ?)",
                (device.endpoint, email),
            )

    # --- Changes by the browser ---

    def replace_device(self, old_endpoint: str, device: PushDevice):
        """The browser has a new subscription in place of an old one."""
        with self._transaction() as cursor:
            old = cursor.execute(
                f"SELECT id FROM {DEVICES} WHERE endpoint = ?", (old_endpoint,)
            ).fetchone()
            if not old or old_endpoint == device.endpoint:
                return
            device_id = RequestStorage.save_device(cursor, device)
            # Ignores the watches that it is linked to already
            cursor.execute(
                f"UPDATE OR IGNORE {LINKS} SET device_id = ? WHERE device_id = ?",
                (device_id, old["id"]),
            )
            RequestStorage.unlink_devices(cursor, "device_id = ?", (old["id"],))
