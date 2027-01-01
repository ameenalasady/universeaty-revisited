"""Shared pieces of the seat alert tests: fake timetable data, outbox and SMTP server."""

import socketserver
import sqlite3
import threading
from email import message_from_string, policy
from unittest.mock import patch

from timetable_checker import timetable_client
from timetable_checker.exceptions import EmailRecipientInvalidError
from timetable_checker.request_storage import RequestStorage

FALL, WINTER = "3202630", "3202710"
TERMS = [{"id": FALL, "name": "Fall 2026"}, {"id": WINTER, "name": "Winter 2027"}]


class FakeFetcher:
    """Serves section data from a dict: {term_id: {course_code: {section: seats}}}."""

    def __init__(self, seats=None):
        self.seats = seats or {}
        self.on_fetch = lambda term_id: None

    def fetch_terms(self):
        return TERMS

    def fetch_courses_for_term(self, term_id):
        return []

    def fetch_termbundle(self):
        return {"academic_groups": {}, "course_attributes": {}, "holiday_schedules": {}}

    def fetch_course_details(self, term_id, course_codes, timeout=None):
        self.on_fetch(term_id)
        return {
            code: {
                "LEC": [
                    {
                        "key": f"{code}-{section}",
                        "section": section,
                        "block_type": "LEC",
                        "open_seats": seats,
                        "total_seats": 100,
                        "teacher": f"Teacher {section}",
                        "location": f"Room {section}",
                        "timeblocks": [
                            {"day_name": "Mon", "start": "08:30", "end": "09:20"}
                        ],
                        "attrs": {},
                    }
                    for section, seats in self.seats.get(term_id, {})
                    .get(code, {})
                    .items()
                ]
            }
            for code in course_codes
        }


def make_client(tmp_path, seats):
    """A client with a temporary database whose checks and workers are run by hand."""
    with (
        patch.object(timetable_client, "TimetableFetcher", lambda base_url: None),
        patch.object(timetable_client.McMasterTimetableClient, "_initialize"),
        patch.object(timetable_client.McMasterTimetableClient, "start_periodic_tasks"),
    ):
        client = timetable_client.McMasterTimetableClient(
            db_path=str(tmp_path / "watches.db")
        )
    client.fetcher = FakeFetcher(seats)
    client.terms = TERMS
    return client


def old_phone_watch(db_path, phone, course, section, term=FALL, status="pending_text"):
    """
    Adds a watch with only a phone number, as an earlier version saved it. The API and
    the storage don't make these any more.
    """
    conn = sqlite3.connect(db_path)
    with conn:
        request_id = conn.execute(
            "INSERT INTO watch_requests (email, phone, phone_agreed_at, term_id, "
            "course_code, section_key, section_display, status) "
            "VALUES (?, ?, '2026-12-01T00:00:00+00:00', ?, ?, ?, ?, ?)",
            (
                RequestStorage.phone_person(phone),
                phone if status == "pending_text" else None,
                term,
                course,
                f"{course}-{section}",
                f"LEC {section}",
                status,
            ),
        ).lastrowid
    conn.close()
    return request_id


def watch(client, email, course, section, term=FALL, phone=None):
    """Without an email address it is one from an earlier version."""
    if not email:
        return old_phone_watch(client.db_path, phone, course, section, term)
    _, request_id = client.storage.add_or_update_request(
        email, term, course, f"{course}-{section}", f"LEC {section}", phone
    )
    return request_id


def rows(client):
    with sqlite3.connect(client.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return {
            row["id"]: dict(row) for row in conn.execute("SELECT * FROM watch_requests")
        }


def statuses(client):
    return {request_id: row["status"] for request_id, row in rows(client).items()}


def expire_backoff(client):
    with sqlite3.connect(client.db_path) as conn:
        conn.execute(
            "UPDATE watch_requests SET last_notify_attempt_at = '2020-01-01T00:00:00+00:00'"
        )


class Outbox:
    """Stands in for PersistentSmtpSender and records what would have been sent."""

    def __init__(self):
        self.sent = []
        self.result = True
        self.before_send = lambda email: None
        self._lock = threading.Lock()

    def __call__(self):  # called by each worker to make its sender
        return self

    def send(self, email, subject, html_body, text_body, headers=None):
        self.before_send(email)
        if self.result == "bad recipient":
            raise EmailRecipientInvalidError(email, "550 no such user")
        if isinstance(self.result, Exception):
            raise self.result
        if self.result:
            with self._lock:
                self.sent.append(
                    {
                        "email": email,
                        "subject": subject,
                        "html": html_body,
                        "text": text_body,
                        "headers": headers or {},
                    }
                )
        return self.result

    def close(self):
        pass


def run_workers(client, count=1):
    """Runs workers until the queue is empty."""
    threads = [
        threading.Thread(target=client._notification_worker) for _ in range(count)
    ]
    for _ in threads:
        client.notification_queue.put(None)
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()


class FakeSmtpServer(socketserver.ThreadingTCPServer):
    """A minimal local SMTP server that keeps the messages it receives."""

    allow_reuse_address = True
    daemon_threads = True

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"220 test\r\n")
            while line := self.rfile.readline():
                command = line.strip().upper()
                if command == b"DATA":
                    self.wfile.write(b"354 go\r\n")
                    body = b""
                    while (data := self.rfile.readline()) != b".\r\n":
                        body += data[1:] if data.startswith(b"..") else data
                    self.server.raw.append(body.decode())
                self.wfile.write(
                    b"221 bye\r\n" if command == b"QUIT" else b"250 ok\r\n"
                )
                if command == b"QUIT":
                    return

    def __init__(self):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.raw = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def messages(self):
        return [message_from_string(raw, policy=policy.default) for raw in self.raw]
