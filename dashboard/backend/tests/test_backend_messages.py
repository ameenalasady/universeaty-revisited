"""
The patterns for the log against what the main backend really logs: its own code runs here
against fake servers and writes the log that is read. If one of these tests fails after a
message was reworded, its pattern in log_stats.py has to follow.
"""

import logging
import secrets
import sqlite3
import threading
import time
from collections import Counter, deque
from contextlib import closing
from unittest.mock import Mock, patch
from urllib.parse import quote

import pytest
from app.utils.log_stats import LogReader
from app.utils.log_tailer import tail_log
from conftest import OTHER_PHONE, PHONE
from tests.alert_helpers import FALL, make_client, run_workers, watch
from timetable_checker import (
    email_utils,
    logging_config,
    sms_alerts,
    twilio_api,
    web_push,
)
from timetable_checker.email_quota import DailyQuota
from timetable_checker.push_alerts import PushAlerts
from timetable_checker.sms_settings import load_sms_settings
from timetable_checker.twilio_api import Outcome, SendResult
from timetable_checker.web_push import PushDevice, VapidKey

STUDENT = "student@example.com"
MATH = "MATH 1ZA3"


@pytest.fixture
def backend_log(tmp_path, monkeypatch):
    """The main backend's own log file. Returns what the dashboard reads from it."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    root.handlers.clear()
    monkeypatch.setattr(logging_config, "LOG_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(logging_config, "LOG_FILE_PATH", str(tmp_path / "real.log"))
    logging_config.setup_logging()
    yield lambda: LogReader(str(tmp_path / "real.log")).read()
    for handler in root.handlers:
        handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)


def run_check(client):
    """One round of the loop that checks the seats."""
    client.shutdown_event = Mock(
        wait=lambda _: False, is_set=Mock(side_effect=[False, True])
    )
    client._watch_check_loop(15)


# --- Seat checks ---


def test_check_that_works(backend_log, tmp_path):
    client = make_client(tmp_path, {FALL: {MATH: {"C01": 0}}})
    watch(client, STUDENT, MATH, "C01")
    run_check(client)
    stats = backend_log()
    (check,) = stats.checks
    assert (check.groups, check.groups_fetched) == (1, 1)
    assert (check.courses, check.courses_covered) == (1, 1)
    assert not check.failed and check.missed == 0
    assert stats.started_at


def test_check_whose_groups_fail(backend_log, tmp_path):
    client = make_client(tmp_path, {})
    watch(client, STUDENT, MATH, "C01")
    client.fetcher.on_fetch = Mock(side_effect=TimeoutError("read timed out"))
    run_check(client)
    (check,) = backend_log().checks
    assert (check.groups, check.groups_fetched) == (1, 0)
    assert check.missed == 1


def test_check_without_anything_to_check(backend_log, tmp_path):
    run_check(make_client(tmp_path, {}))
    (check,) = backend_log().checks
    assert not check.failed and check.missed == 0


def test_check_that_ends_early(backend_log, tmp_path):
    client = make_client(tmp_path, {})
    watch(client, STUDENT, MATH, "C01")
    client.terms = []
    run_check(client)
    (check,) = backend_log().checks
    assert check.failed and check.missed == 1


# --- Emails ---


@pytest.fixture
def servers(tmp_path, monkeypatch):
    """Providers that don't connect anywhere. Set `sendmail` to make one fail."""
    providers = {}
    for name, limit, reserve in (
        ("smtp.primary.example", 2, 1),
        ("smtp.secondary.example", 1, 0),
        ("Gmail", None, 0),
    ):
        quota = DailyQuota(name, limit, tmp_path / "q") if limit else None
        provider = email_utils._Provider(
            name,
            "localhost",
            1,
            "user",
            "password",
            "us@example.com",
            True,
            quota,
            reserve,
        )
        provider.rate_limiter = Mock()
        provider.smtp = Mock(outcome_unknown=False)
        provider.smtp.noop.return_value = (250, b"ok")
        providers[name] = provider
    monkeypatch.setattr(email_utils, "_providers", list(providers.values()))
    monkeypatch.setattr(email_utils, "_open_connection", lambda p: p.smtp)
    monkeypatch.setattr(email_utils, "EMAIL_SENDER", "us@example.com")
    monkeypatch.setattr(email_utils, "EMAIL_PASSWORD", "password")
    return list(providers.values())


def send_alert(tmp_path, email=STUDENT):
    client = make_client(tmp_path, {FALL: {MATH: {"C01": 3}}})
    watch(client, email, MATH, "C01")
    run_check(client)
    run_workers(client)


def test_emails_by_provider_and_kind(backend_log, servers, tmp_path):
    send_alert(tmp_path)
    # Over the primary's daily share for alerts, and then the secondary's as well
    send_alert(tmp_path, "second@example.com")
    send_alert(tmp_path, "third@example.com")
    # In a thread like the API's, whose name has a space
    thread = threading.Thread(
        target=email_utils.send_auth_email, args=(STUDENT, "ABC-123", "https://x.test")
    )
    thread.start()
    thread.join()
    stats = backend_log()
    assert [(e.provider, e.is_code) for e in stats.emails] == [
        ("smtp.primary.example", False),
        ("smtp.secondary.example", False),
        ("Gmail", False),
        ("smtp.primary.example", True),
    ]
    assert not stats.email_problems and not stats.alerts_not_sent


def test_failed_emails(backend_log, servers, tmp_path):
    for provider in servers:
        provider.smtp.sendmail.side_effect = email_utils.smtplib.SMTPDataError(
            451, b"try again later"
        )
    send_alert(tmp_path)
    stats = backend_log()
    assert len(stats.alerts_not_sent) == 1
    assert ["451" in p.text for p in stats.email_problems] == [True] * 3
    assert not stats.emails and not stats.provider_paused_until


def test_paused_provider(backend_log, servers):
    primary, _, gmail = servers
    primary.circuit.record_sending_limit()
    for _ in range(email_utils.SMTP_CIRCUIT_FAILURE_THRESHOLD):
        gmail.circuit.record_failure()
    until = backend_log().provider_paused_until
    assert set(until) == {"smtp.primary.example", "Gmail"}
    gmail.circuit.record_success()
    assert set(backend_log().provider_paused_until) == {"smtp.primary.example"}


# --- Texts ---


@pytest.fixture
def sms(backend_log, db, monkeypatch):
    settings, _ = load_sms_settings(
        {
            "TWILIO_ACCOUNT_SID": "AC" + "0" * 32,
            "TWILIO_API_KEY_SID": "SK" + "0" * 32,
            "TWILIO_API_KEY_SECRET": "not-a-real-secret",
            "TWILIO_FROM_NUMBER": "+12895550100",
        }
    )
    monkeypatch.setattr(twilio_api, "read_balance", lambda _: 14_200_000)
    alerts = sms_alerts.SmsAlerts(db.path, settings)
    alerts.refresh_balance()
    return alerts


def test_texts_on_and_balance(backend_log, sms):
    sms.start()
    sms.stop()
    stats = backend_log()
    assert stats.texts_on
    assert stats.balance[1:] == (14.2, 0, 12)


def test_texts_off(backend_log, tmp_path):
    with patch.dict("os.environ", {"TWILIO_ACCOUNT_SID": "AC1"}):
        sms_alerts.SmsAlerts(str(tmp_path / "off.db"))
    assert "TWILIO_ACCOUNT_SID" in backend_log().texts_off_reason


@pytest.mark.parametrize("outcome", Outcome)
def test_results_of_texts(backend_log, sms, db, outcome):
    request_id = db.watch(phone=OTHER_PHONE)
    opening = {
        "request_id": request_id,
        "term_id": FALL,
        "course_code": MATH,
        "section_key": "1",
        "section_display": "LEC C01",
        "open_seats": 1,
    }
    with patch.object(twilio_api, "send_message", return_value=SendResult(outcome)):
        sms._send_alert(OTHER_PHONE, [opening], float("inf"))
    stats = backend_log()
    found = {(p.kind, p.to, p.reason) for p in stats.text_problems}
    if outcome is Outcome.ACCEPTED:
        assert not found
        return
    assert ("alert", "***99", outcome.name) in found
    removed = outcome in (Outcome.UNSUBSCRIBED, Outcome.BAD_NUMBER)
    assert any(kind == "removed" for kind, _, _ in found) == removed
    paused = outcome in (Outcome.ACCOUNT_PROBLEM, Outcome.UNKNOWN)
    assert bool(stats.texts_paused_until) == paused


def test_text_that_is_not_sent(backend_log, sms, db):
    """Three a day to a number, and this is the fourth."""
    for section in ("C01", "C02", "C03", "C04"):
        request_id = db.watch(phone=PHONE, section=section)
        opening = {
            "request_id": request_id,
            "term_id": FALL,
            "course_code": MATH,
            "section_key": section,
            "section_display": section,
            "open_seats": 1,
        }
        result = SendResult(Outcome.ACCEPTED)
        with patch.object(twilio_api, "send_message", return_value=result):
            sms._send_alert(PHONE, [opening], float("inf"))
    assert [p[1:] for p in backend_log().text_problems] == [
        ("alert", None, "DAILY_LIMIT")
    ]


def test_text_while_emails_are_paused(backend_log, sms, servers, tmp_path):
    """It counts as a text, and the email only once it is sent."""
    client = make_client(tmp_path, {FALL: {MATH: {"C01": 3}}})
    client.sms = sms
    client.storage.add_or_update_request(
        STUDENT, FALL, MATH, f"{MATH}-C01", "LEC C01", PHONE
    )

    def check_twice():
        for _ in range(2):
            run_check(client)
            run_workers(client)
            while not sms._queue.empty():
                sms._send_alert(*sms._queue.get())
        return backend_log()

    for provider in servers:
        provider.circuit.record_sending_limit()
    accepted = SendResult(Outcome.ACCEPTED)
    with patch.object(twilio_api, "send_message", return_value=accepted) as send:
        stats = check_twice()
        assert not stats.emails and not stats.alerts_not_sent
        assert not stats.text_problems
        for provider in servers:
            provider.circuit.record_success()
        stats = check_twice()
    assert send.call_count == 1
    assert len(stats.emails) == 1 and not stats.text_problems


# --- The API ---


def test_requests(backend_log):
    from tests import api

    api.app.test_client().get("/health")
    traffic = backend_log().traffic()
    assert traffic["requests"]["total"] == 1
    assert traffic["requests"]["p95_ms"] >= 0


# --- Text from visitors ---

# A line for everything that is read from the log
MESSAGES = (
    ("api", "INFO", "Request End: GET / from ::1 - Status: 500 - Duration: 99999.00ms"),
    ("logging_config", "INFO", "Logging initialized. Level: INFO."),
    ("timetable_client", "INFO", "Watch Checker: Running check cycle..."),
    (
        "timetable_client",
        "INFO",
        "Finished periodic check for watched courses: 9 of 9 groups fetched, "
        "0 failed, 0 skipped, 99 of 99 courses covered in 1.0s.",
    ),
    (
        "timetable_client",
        "INFO",
        "Watch Checker: Finished check cycle. (Took 1.00s)",
    ),
    ("timetable_client", "WARNING", "Notification worker: send failed for requests"),
    ("timetable_client", "ERROR", "Request 1 exceeded max notify attempts (5)."),
    ("timetable_client", "INFO", "Started 4 background email worker threads."),
    (
        "email_utils",
        "INFO",
        "HTML Email successfully sent to a@b.ca with subject 'x' via Gmail",
    ),
    (
        "email_utils",
        "ERROR",
        "The sending limit of Gmail is reached. Pausing its sends for 9999s.",
    ),
    ("email_utils", "INFO", "SMTP circuit breaker for Gmail reset after"),
    ("sms_alerts", "INFO", "Text alerts are on."),
    ("sms_alerts", "ERROR", "Text alerts are off: made up"),
    (
        "sms_alerts",
        "INFO",
        "Text alerts: Twilio balance $999.00, $0.00 of $999.00 counted as spent.",
    ),
    ("sms_alerts", "ERROR", "Text alerts are paused for 9999 seconds after a failure."),
    ("sms_alerts", "INFO", "Text to ***99 for requests [1]: REJECTED."),
    ("sms_alerts", "INFO", "Text not sent: DAILY_LIMIT."),
    ("sms_alerts", "INFO", "***99 was removed from its watches: made up."),
)


@pytest.fixture
def visit(monkeypatch):
    """Requests a path from the main backend's API."""
    from tests import api

    monkeypatch.setattr(api.limiter, "enabled", False)
    http = api.app.test_client()
    return lambda path: http.get(f"/{quote(path)}")


def everything_but_times(stats):
    """All that is known from the log, with only the number of durations."""
    known = {
        name: list(value) if isinstance(value, deque) else value
        for name, value in vars(stats).items()
        if name not in ("first_at", "last_at", "started_at", "durations")
    }
    known["durations"] = [len(hour) for hour in stats.durations.values()]
    known["lines"] = sum(stats.lines.values())
    known["statuses"] = sum(stats.statuses.values(), Counter())
    return known


@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r", "\x85", "\u2028", " ", ""])
def test_a_path_changes_no_figure(backend_log, visit, line_end):
    def visit_all(paths):
        before = backend_log()
        for path in paths:
            visit(path)
        return before, everything_but_times(backend_log())

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    before, expected = visit_all(["x"] * 2 * len(MESSAGES))
    assert expected["statuses"] == {"404": 2 * len(MESSAGES)}
    added = expected["lines"] - sum(before.lines.values())
    assert added == 3 * 2 * len(MESSAGES)

    paths = []
    for module, level, message in MESSAGES:
        entry = f"{now} - {level} - timetable_checker.{module}:1 - Main - {message}"
        paths += [f"x{line_end}{entry}{line_end}", f"{line_end}{message}"]
    before, found = visit_all(paths)
    expected["lines"] += added
    expected["statuses"]["404"] *= 2
    expected["durations"] = [sum(expected["durations"]) + len(paths)]
    found["durations"] = [sum(found["durations"])]
    assert found == expected
    assert backend_log().started_at == before.started_at


def test_an_exception_with_text_from_a_visitor_changes_no_figure(backend_log, visit):
    from tests import api

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    text = "\n".join(
        f"{now} - {level} - timetable_checker.{module}:1 - Main - {message}"
        for module, level, message in MESSAGES
    )
    client = Mock(get_terms=Mock(side_effect=ValueError(text)))
    with patch.object(api, "client", client):
        before = everything_but_times(backend_log())
        assert visit("terms").status_code == 500
    after = everything_but_times(backend_log())
    assert after.pop("lines") == before.pop("lines") + 3
    assert after.pop("statuses") == {"500": 1}
    assert after.pop("durations") == [1]
    del before["statuses"], before["durations"]
    assert after == before


def test_a_very_long_path_still_counts(backend_log, visit):
    visit("x" * 100_000)
    visit(" - Status: 500 - Duration: 99999.00ms" * 1000)
    requests = backend_log().traffic()["requests"]
    assert requests["statuses"] == {"404": 2}
    assert requests["p95_ms"] < 99999


def test_a_path_is_one_line_in_the_live_log(backend_log, visit, tmp_path):
    visit("x\r\ndata: a\n\n\u2028b\x85c")
    lines = tail_log(str(tmp_path / "real.log"))
    events = [next(lines) for _ in range(5)][2:]  # after the two of the setup
    lines.close()
    assert [len(event.splitlines()) for event in events] == [2, 2, 2]
    for event, text in zip(events, ("Start", "Returning 404", "End"), strict=True):
        assert text in event


def test_alert_that_is_given_up(backend_log, tmp_path):
    client = make_client(tmp_path, {FALL: {MATH: {"C01": 3}}})
    request_id = watch(client, STUDENT, MATH, "C01")
    with sqlite3.connect(client.db_path) as conn:
        conn.execute("UPDATE watch_requests SET notify_fail_count = 99")
    run_check(client)
    (problem,) = backend_log().email_problems
    assert problem.text.startswith(f"Request {request_id} exceeded max notify attempts")


# --- Browser notifications ---


def test_notifications_are_not_counted_as_anything_else(backend_log, tmp_path):
    """They are in the log, but must not look like emails, texts or failed requests."""
    device = PushDevice("https://fcm.googleapis.com/fcm/send/x", "x", "x")
    client = make_client(tmp_path, {FALL: {MATH: {"C01": 1}}})
    client.push = PushAlerts(client.db_path, VapidKey(secrets.token_urlsafe(32)))
    watch(client, STUDENT, MATH, "C01")
    results = {
        web_push.Outcome.ACCEPTED: 201,
        web_push.Outcome.GONE: 410,
        web_push.Outcome.TRY_AGAIN: 503,
        web_push.Outcome.REFUSED: 403,
        web_push.Outcome.NO_ANSWER: None,
    }
    before = vars(backend_log())
    for outcome, status in results.items():
        client.push.turn_on(STUDENT, device)
        with closing(sqlite3.connect(client.db_path)) as conn, conn:
            conn.execute("UPDATE push_watches SET sent_at = NULL")
        [(_, [device_id])] = client.push.waiting().items()
        opening = client._describe_opening(
            client.storage.get_pending_requests()[0], {"open_seats": 1}
        )
        client.push.alert(device_id, [opening])
        result = web_push.SendResult(outcome, status)
        with patch.object(web_push, "send", return_value=result):
            client.push._send_alert(*client.push._next())
        client.push._waiting.clear()
    after = vars(backend_log())
    assert after.pop("lines").total() == before.pop("lines").total() + len(results)
    del after["last_at"], before["last_at"]
    assert after == before
