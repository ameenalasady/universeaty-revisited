"""The queries on the database: counts, filters, finished terms, and nothing missing."""

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from app.utils import terms
from conftest import FALL, OTHER_PHONE, PHONE, WINTER


@pytest.fixture
def watches(db):
    return {
        "email": db.watch("ana@example.com"),
        "both": db.watch("bo@example.com", OTHER_PHONE),
        "phone": db.watch(phone=PHONE),
        "ended": db.watch("ana@example.com", term=FALL),
        "ended_phone": db.watch(phone=PHONE, term=FALL),
    }


def ids(reply):
    return {row["id"] for row in reply["watches"]}


def test_overview(get, db, watches):
    db.execute(
        "UPDATE watch_requests SET status = 'odd' WHERE id = ?", db.watch("c@c.ca")
    )
    data = get("/api/db/overview")
    counts = data["status_counts"]
    assert (counts["pending"], counts["term_ended"]) == (3, 2)
    assert data["pending_contacts"] == {"email": 1, "both": 1, "phone": 1}
    assert (data["unique_users"], data["phone_only_users"]) == (4, 1)
    assert data["daily_series"][-1]["created"] == 6
    assert len(data["daily_series"]) == 14


def test_days_without_snapshots_stay_in_the_chart(get, db, watches):
    db.execute(
        "INSERT INTO seat_snapshots (term_id, course_code, section_key, open_seats, "
        "total_seats) VALUES ('1', 'X', 'Y', 2, 9)"
    )
    data = get("/api/db/overview")
    assert [day["snapshots"] for day in data["daily_series"]] == [0] * 13 + [1]
    assert data["openings_7d"] == data["total_snapshots"] == 1


@pytest.mark.parametrize(
    "query, expected",
    [
        ("status=pending", {"email", "both", "phone"}),
        ("status=term_ended", {"ended", "ended_phone"}),
        ("status=cancelled", set()),
        ("contact=phone", {"phone", "ended_phone"}),
        ("contact=both", {"both"}),
        ("contact=email&status=pending", {"email"}),
        (f"term={FALL}", {"ended", "ended_phone"}),
        ("search=ANA", {"email", "ended"}),
        ("search=math%201z", {"email", "both", "phone", "ended", "ended_phone"}),
        ("search=99", {"both"}),
        ("search=***23", {"phone", "ended_phone"}),
        # Not the hash that is stored in place of an address
        ("search=phone:", set()),
        ("search=%25", set()),
    ],
)
def test_filters(get, watches, query, expected):
    assert ids(get(f"/api/db/watches?{query}")) == {watches[name] for name in expected}


def test_invalid_filters(get, db):
    get("/api/db/watches?status=nope", status=400)
    get("/api/db/watches?contact=nope", status=400)
    assert get("/api/db/watches?page=x&limit=y")["limit"] == 25


def test_rows_never_have_a_full_number(get, watches):
    replies = [get(f"/api/db/{name}") for name in ("overview", "top", "watches")]
    text = json.dumps(replies)
    assert PHONE[2:] not in text and OTHER_PHONE[2:] not in text
    row = next(r for r in replies[2]["watches"] if r["id"] == watches["phone"])
    assert (row["email"], row["phone_digits"], row["contact"]) == (None, "23", "phone")
    assert (row["status"], row["term_name"]) == ("pending", "2027 Winter")
    assert row["created_at"].endswith("Z")


def test_top_users_can_be_searched_for(get, watches):
    user = next(u for u in get("/api/db/top")["top_users"] if u["phone_id"])
    assert (user["email"], user["phone_digits"], user["watch_count"]) == (None, "23", 2)
    found = ids(get(f"/api/db/watches?search={user['phone_id']}"))
    assert found == {watches["phone"], watches["ended_phone"]}


def test_recent_counts_go_by_the_time_and_not_the_day(get, db, watches):
    # notified_at is saved as "2027-01-01T...", and was compared with "2027-01-01 ..."
    for name, hours in (("email", 23), ("both", 25)):
        db.execute(
            "UPDATE watch_requests SET notified_at = "
            "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', ?) WHERE id = ?",
            f"-{hours} hours",
            watches[name],
        )
    assert get("/api/db/overview")["notified_24h"] == 1


# --- Finished terms ---


def test_names_from_the_api_come_first_and_are_remembered(monkeypatch, db, get):
    db.watch("ana@example.com", term="99")
    monkeypatch.setattr(terms, "_fetch_names", lambda: {"99": "2026 Spring/Summer"})
    assert get("/api/db/overview")["status_counts"]["term_ended"] == 1
    monkeypatch.setattr(terms, "_next_refresh", 0.0)
    monkeypatch.setattr(terms, "_fetch_names", lambda: 1 / 0)
    assert terms.term_name("99") == "2026 Spring/Summer"


def test_reply_of_the_api(monkeypatch):
    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/terms" else 404)
            self.end_headers()
            self.wfile.write(b'[{"id": "98", "name": "2026 Fall", "finished": true}]')

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Api) as server:
        threading.Thread(target=server.handle_request, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(terms, "API_URL", url)
        assert terms.term_name("98") == "2026 Fall"
    assert terms.is_term_finished("98")


def test_terms_without_the_api():
    assert terms.term_name(WINTER) == "2027 Winter"
    assert not terms.is_term_finished(WINTER)
    assert terms.is_term_finished(FALL)
    assert terms.term_name("99") == "99"
    assert not terms.is_term_finished("99")


# --- Older and incomplete databases ---


def test_before_phone_numbers(get, db, watches):
    conn = sqlite3.connect(db.path)
    conn.executescript(
        """CREATE TABLE old AS SELECT id, email, term_id, course_code, section_key,
               section_display, status, created_at, last_checked_at, notified_at
           FROM watch_requests WHERE email LIKE '%@%';
           DROP TABLE watch_requests; ALTER TABLE old RENAME TO watch_requests"""
    )
    conn.close()
    assert get("/api/db/overview")["pending_contacts"] == {
        "email": 2,
        "both": 0,
        "phone": 0,
    }
    row = get("/api/db/watches")["watches"][0]
    assert row["phone_digits"] is None and row["notify_fail_count"] == 0


def test_without_any_tables(get, tmp_path):
    sqlite3.connect(tmp_path / "watches.db").execute("CREATE TABLE x (y)")
    assert get("/api/db/overview")["total_watches"] == 0
    assert get("/api/db/top")["top_users"] == []
    assert get("/api/db/watches")["watches"] == []
    assert get("/api/health")["texts"]["state"] == "not_set_up"


def test_without_a_database(get):
    for path in ("db/overview", "db/top", "db/watches"):
        assert "error" in get(f"/api/{path}", status=500)
    health = get("/api/health")
    assert health["seat_checks"] and health["error"] and not health["email"]
