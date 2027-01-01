# dashboard/backend/app/routes/database.py
import re
import time
from datetime import UTC, datetime

from app.utils.cache import ttl_cache
from app.utils.database import columns, connect, rows, watches
from app.utils.health import CHART_DAYS, DAY, last_days
from app.utils.terms import is_term_finished, term_name
from flask import Blueprint, jsonify, request

database_bp = Blueprint("database", __name__)

VALID_STATUSES = {"pending", "term_ended", "notified", "error", "cancelled"}
VALID_CONTACTS = {"email", "phone", "both"}
MAX_LIMIT = 100


def _hours_ago(hours):
    """A time to compare with those from watches()."""
    at = datetime.fromtimestamp(time.time() - hours * 3600, UTC)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _count(conn, table, where="1"):
    if not columns(conn, table):
        return 0
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


def _per_day(conn, source, column, which="0"):
    """
    How many rows there are for each of the last days, in this machine's time zone, and
    for how many of them `which` is true: {"2026-12-31": (20, 5)}.
    """
    # Grouped by the hour first, because working out the local date is slow. Both formats
    # of times in the database start like "2026-12-31 23".
    start = datetime.fromtimestamp(time.time() - (CHART_DAYS + 1) * DAY, UTC)
    return {
        row["day"]: (row["count"], row["which"])
        for row in conn.execute(
            f"""SELECT date(hour || ':00', 'localtime') AS day,
                       SUM(count) AS count, SUM(which) AS which
                FROM (SELECT substr({column}, 1, 13) AS hour,
                             COUNT(*) AS count, SUM({which}) AS which
                      FROM {source} WHERE {column} > ? GROUP BY hour)
                GROUP BY day""",
            (str(start.date()),),
        )
    }


# Seat snapshots are nearly the whole database, so everything about them is worked out
# together, and less often than the rest.
@ttl_cache(ttl_seconds=300)
def _snapshot_stats():
    with connect() as conn:
        if not columns(conn, "seat_snapshots"):
            return {"total": 0, "last_24h": 0, "openings": [], "per_day": {}}
        openings = rows(
            conn,
            """SELECT course_code, COUNT(*) AS openings FROM (
                   SELECT course_code, open_seats, LAG(open_seats) OVER (
                       PARTITION BY term_id, course_code, section_key
                       ORDER BY recorded_at
                   ) AS previous
                   FROM seat_snapshots WHERE recorded_at > datetime('now', '-7 days')
               ) WHERE open_seats > 0 AND (previous IS NULL OR previous = 0)
               GROUP BY course_code ORDER BY openings DESC""",
        )
        return {
            "total": _count(conn, "seat_snapshots"),
            "last_24h": _count(
                conn, "seat_snapshots", "recorded_at > datetime('now', '-1 day')"
            ),
            "openings": openings,
            "per_day": _per_day(
                conn, "seat_snapshots", "recorded_at", "open_seats > 0"
            ),
        }


@ttl_cache(ttl_seconds=30)
def _overview_payload():
    snapshots = _snapshot_stats()
    with connect() as conn:
        source = watches(conn)
        day_ago = _hours_ago(24)
        totals = rows(
            conn,
            f"""SELECT COUNT(*) AS total_watches,
                       COUNT(DISTINCT course_code) AS watched_courses,
                       COUNT(DISTINCT person) AS unique_users,
                       COUNT(DISTINCT CASE contact WHEN 'phone' THEN person END)
                           AS phone_only_users,
                       COUNT(DISTINCT term_id) AS terms_with_watches,
                       MIN(CASE status WHEN 'pending' THEN created_at END)
                           AS oldest_pending_at,
                       COALESCE(SUM(notified_at > ?), 0) AS notified_24h,
                       COALESCE(SUM(created_at > ?), 0) AS created_24h
                FROM {source}""",
            (day_ago, day_ago),
        )[0]

        status_counts = dict.fromkeys(VALID_STATUSES, 0)
        pending_contacts = dict.fromkeys(VALID_CONTACTS, 0)
        for row in rows(
            conn,
            f"SELECT status, contact, COUNT(*) AS count FROM {source} GROUP BY 1, 2",
        ):
            status_counts.setdefault(row["status"], 0)
            status_counts[row["status"]] += row["count"]
            if row["status"] == "pending":
                pending_contacts[row["contact"]] = row["count"]

        created = _per_day(conn, source, "created_at")
        notified = _per_day(conn, source, "notified_at")
        none = (0, 0)
        return {
            **totals,
            "status_counts": status_counts,
            "pending_contacts": pending_contacts,
            "course_offerings": _count(conn, "course_offerings"),
            "total_snapshots": snapshots["total"],
            "snapshots_24h": snapshots["last_24h"],
            "openings_7d": sum(row["openings"] for row in snapshots["openings"]),
            "auth_tokens_24h": _count(
                conn, "auth_tokens", "created_at > datetime('now', '-1 day')"
            ),
            "auth_tokens_7d": _count(
                conn, "auth_tokens", "created_at > datetime('now', '-7 days')"
            ),
            "daily_series": [
                {
                    "date": day,
                    "snapshots": snapshots["per_day"].get(day, none)[0],
                    "open_snapshots": snapshots["per_day"].get(day, none)[1],
                    "created": created.get(day, none)[0],
                    "notified": notified.get(day, none)[0],
                }
                for day in last_days(CHART_DAYS, time.time())
            ],
        }


@database_bp.route("/api/db/summary", methods=["GET"])
def db_summary():
    data = _overview_payload()
    return jsonify(
        {
            "total_watches": data["total_watches"],
            "status_counts": data["status_counts"],
            "watched_courses": data["watched_courses"],
            "total_snapshots": data["total_snapshots"],
        }
    )


@database_bp.route("/api/db/overview", methods=["GET"])
def db_overview():
    try:
        return jsonify(_overview_payload())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@ttl_cache(ttl_seconds=60)
def _top_payload():
    openings = _snapshot_stats()["openings"]
    with connect() as conn:
        source = watches(conn)
        terms = rows(
            conn,
            f"SELECT term_id, COUNT(*) AS watch_count FROM {source} "
            "GROUP BY term_id ORDER BY term_id DESC",
        )
        return {
            "top_courses": rows(
                conn,
                f"""SELECT course_code, COUNT(*) AS watch_count,
                           COUNT(DISTINCT person) AS users,
                           SUM(status = 'notified') AS notified,
                           SUM(status = 'pending') AS pending
                    FROM {source}
                    GROUP BY course_code ORDER BY watch_count DESC LIMIT 10""",
            ),
            "top_openings": openings[:10],
            # The start of the hash tells people without an email address apart
            "top_users": rows(
                conn,
                f"""SELECT email, substr(CASE WHEN email IS NULL THEN person END, 7, 8)
                               AS phone_id,
                           MAX(phone_digits) AS phone_digits, COUNT(*) AS watch_count,
                           SUM(status = 'notified') AS notified
                    FROM {source}
                    GROUP BY person ORDER BY watch_count DESC LIMIT 10""",
            ),
            "terms": [
                {
                    **term,
                    "name": term_name(term["term_id"]),
                    "finished": is_term_finished(term["term_id"]),
                }
                for term in terms
            ],
        }


@database_bp.route("/api/db/top", methods=["GET"])
def db_top():
    try:
        return jsonify(_top_payload())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _escape_like(term):
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _whole_number(name, default):
    try:
        return max(int(request.args.get(name, default)), 1)
    except ValueError:
        return default


@database_bp.route("/api/db/watches", methods=["GET"])
def db_watches():
    page = _whole_number("page", 1)
    limit = min(_whole_number("limit", 25), MAX_LIMIT)
    search = request.args.get("search", "").strip()

    conditions, params = ["1"], []
    for name, column, valid in (
        ("status", "status", VALID_STATUSES),
        ("contact", "contact", VALID_CONTACTS),
        ("term", "term_id", None),
    ):
        value = request.args.get(name, "").strip()
        if value and valid and value not in valid:
            options = ", ".join(sorted(valid))
            return jsonify(
                {"error": f"Invalid {name} '{value}'. Valid: {options}"}
            ), 400
        if value:
            conditions.append(f"{column} = ?")
            params.append(value)

    if search:
        # LIKE ignores case
        like = f"%{_escape_like(search)}%"
        matches = ["course_code LIKE ? ESCAPE '\\'", "email LIKE ? ESCAPE '\\'"]
        params += [like, like]
        # Of a number there are only the last two digits, and the start of its hash as
        # shown under Top Users
        if re.fullmatch(r"\W*\d\d", search):
            matches.append("phone_digits = ?")
            params.append(search[-2:])
        if re.fullmatch(r"[0-9a-f]{8}", search):
            matches.append("person LIKE ?")
            params.append(f"phone:{search}%")
        conditions.append(f"({' OR '.join(matches)})")

    try:
        with connect() as conn:
            query = f"FROM {watches(conn)} WHERE {' AND '.join(conditions)}"
            total = conn.execute(f"SELECT COUNT(*) {query}", params).fetchone()[0]
            found = rows(
                conn,
                f"""SELECT id, term_id, course_code, section_key, section_display, email,
                           phone_digits, contact, status, created_at, last_checked_at,
                           notified_at, notify_fail_count, last_notify_attempt_at
                    {query} ORDER BY id DESC LIMIT ? OFFSET ?""",
                [*params, limit, (page - 1) * limit],
            )
        for row in found:
            row["term_name"] = term_name(row["term_id"])
        return jsonify(
            {
                "watches": found,
                "total": total,
                "page": page,
                "pages": (total + limit - 1) // limit,
                "limit": limit,
            }
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500
