# dashboard/backend/app/utils/database.py
import functools
import sqlite3
from contextlib import contextmanager

from app.config import DATABASE_PATH
from app.utils.terms import is_term_finished


@contextmanager
def connect():
    """A read-only connection to the main backend's database."""
    conn = sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        # Called for every pending watch, and there are only a few terms
        conn.create_function("term_finished", 1, functools.cache(is_term_finished))
        yield conn
    finally:
        conn.close()


def columns(conn, table):
    """The names of a table's columns. Empty if there is no such table."""
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def rows(conn, sql, params=()):
    return [dict(row) for row in conn.execute(sql, params)]


def watches(conn):
    """
    The watches as a subquery, as they should be shown:

    - A watch with only a phone number has "phone:" and a hash of the number in place of an
      email address. Here `person` has whichever it is, and `email` only a real address.
    - Of a phone number there are only the last two digits. The main backend deletes the
      number when the watch is over, so a watch that had both then counts as "email".
    - "pending_text" (pending, with only a number) is "pending", and pending watches of
      finished terms are "term_ended". Nothing ends those, but they aren't checked.
    - Times are in one format, in UTC. The database has two.

    Columns that an older database lacks are NULL, and without the table there are no rows.
    """
    present = columns(conn, "watch_requests")

    def column(name):
        return name if name in present else "NULL"

    def utc(name):
        return f"strftime('%Y-%m-%dT%H:%M:%SZ', {column(name)}) AS {name}"

    phone = column("phone")
    return f"""(
        SELECT {", ".join(f"{column(name)} AS {name}" for name in ("id", "term_id", "course_code", "section_key", "section_display"))},
               {column("email")} AS person,
               CASE WHEN {column("email")} NOT LIKE 'phone:%' THEN {column("email")} END AS email,
               substr({phone}, -2) AS phone_digits,
               CASE WHEN {column("email")} LIKE 'phone:%' THEN 'phone'
                    WHEN {phone} IS NOT NULL THEN 'both'
                    ELSE 'email' END AS contact,
               CASE WHEN {column("status")} NOT IN ('pending', 'pending_text')
                    THEN {column("status")}
                    WHEN term_finished({column("term_id")}) THEN 'term_ended'
                    ELSE 'pending' END AS status,
               {utc("created_at")}, {utc("last_checked_at")}, {utc("notified_at")},
               {utc("last_notify_attempt_at")},
               COALESCE({column("notify_fail_count")}, 0) AS notify_fail_count
        FROM {"watch_requests" if present else "(SELECT 1) WHERE 0"}
    )"""
