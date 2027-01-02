import re
import threading

import pytest

from timetable_checker import alert_links, email_utils
from timetable_checker.config import NOTIFY_MAX_ATTEMPTS

from .alert_helpers import (
    FALL,
    WINTER,
    Outbox,
    expire_backoff,
    make_client,
    rows,
    run_workers,
    statuses,
    watch,
)

EMAIL, OTHER = "student@example.com", "someone.else@example.com"
CHEM, MATH = "CHEM 1A03", "MATH 1ZA3"


@pytest.fixture
def outbox(monkeypatch):
    box = Outbox()
    monkeypatch.setattr(email_utils, "PersistentSmtpSender", box)
    monkeypatch.setattr(email_utils, "is_smtp_circuit_open", lambda: False)
    monkeypatch.setattr(alert_links, "PUBLIC_API_URL", "https://api.example.com")
    return box


def cycle(client, workers=1):
    client._check_watched_courses()
    run_workers(client, workers)


def sections(*names, seats=1):
    return dict.fromkeys(names, seats)


def test_single_opening(tmp_path, outbox):
    client = make_client(tmp_path, {FALL: {CHEM: {"C01": 3, "C02": 0}}})
    opened = watch(client, EMAIL, CHEM, "C01")
    full = watch(client, EMAIL, CHEM, "C02")
    cycle(client)

    [email] = outbox.sent
    assert email["subject"].startswith(f"{CHEM} LEC C01: 3 seats open (")
    for body in (email["text"], email["html"]):
        assert "3 seats open" in body
        assert "Mon 08:30–09:20" in body
    assert email["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert statuses(client) == {opened: "notified", full: "pending"}
    assert rows(client)[full]["last_checked_at"]


def test_several_openings_in_one_course(tmp_path, outbox):
    client = make_client(tmp_path, {FALL: {CHEM: {"C01": 3, "C02": 1, "C03": 2}}})
    for section in ("C01", "C02", "C03"):
        watch(client, EMAIL, CHEM, section)
    cycle(client)

    [email] = outbox.sent
    assert email["subject"].startswith(f"3 sections open in {CHEM} (")
    assert "List-Unsubscribe" in email["headers"]
    for body in (email["text"], email["html"]):
        assert "3 seats" in body
        assert "1 seat" in body
        for section in ("C01", "C02", "C03"):
            assert f"LEC {section}" in body
            assert f"Teacher {section}" in body
            assert f"Room {section}" in body
        assert body.count("criteria.jsp") == 1
        assert "08:30" in body
        assert "?stop=" in body
    assert set(statuses(client).values()) == {"notified"}


def test_mixed_courses_and_terms(tmp_path, outbox):
    client = make_client(
        tmp_path,
        {
            FALL: {CHEM: sections("C01", "C02"), MATH: sections("C01")},
            WINTER: {CHEM: sections("C05")},
        },
    )
    # Added out of order, so grouping can't rely on neighbours
    watch(client, EMAIL, CHEM, "C01")
    watch(client, EMAIL, CHEM, "C05", WINTER)
    watch(client, EMAIL, MATH, "C01")
    watch(client, EMAIL, CHEM, "C02")
    watch(client, OTHER, MATH, "C01")
    cycle(client)

    by_email = {email["email"]: email for email in outbox.sent}
    assert len(outbox.sent) == 2
    assert by_email[OTHER]["subject"].startswith(f"{MATH} LEC C01: 1 seat open (")
    mine = by_email[EMAIL]
    assert mine["subject"].startswith(f"4 sections open in {CHEM} and {MATH} (")
    headings = re.findall(r"^(.*)\nRegister: ", mine["text"], re.MULTILINE)
    assert headings == [
        f"{CHEM}, Fall 2026",
        f"{MATH}, Fall 2026",
        f"{CHEM}, Winter 2027",
    ]
    for term, course in ((FALL, CHEM), (FALL, MATH), (WINTER, CHEM)):
        link = f"term={term}&course_0_0={course.replace(' ', '-')}"
        assert mine["text"].count(link) == 1
        assert mine["html"].count(link.replace("&", "&amp;")) == 1
    assert set(statuses(client).values()) == {"notified"}


def test_subject_with_many_courses(tmp_path, outbox):
    courses = [f"MATH {n}AA3" for n in range(1, 5)]
    client = make_client(tmp_path, {FALL: {c: sections("C01") for c in courses}})
    for course in courses:
        watch(client, EMAIL, course, "C01")
    cycle(client)
    assert outbox.sent[0]["subject"].startswith(
        "4 sections open in MATH 1AA3, MATH 2AA3 and 2 more ("
    )


def test_alert_does_not_wait_for_terms_it_does_not_need(tmp_path, outbox):
    client = make_client(
        tmp_path,
        {FALL: {CHEM: sections("C01", "C02")}, WINTER: {CHEM: sections("C05")}},
    )
    watch(client, EMAIL, CHEM, "C01")  # Fall only
    watch(client, OTHER, CHEM, "C02")  # both terms
    watch(client, OTHER, CHEM, "C05", WINTER)
    queued_at_fetch = {}

    def on_fetch(term_id):
        queued_at_fetch[term_id] = [
            task["email"] for task in client.notification_queue.queue
        ]

    client.fetcher.on_fetch = on_fetch
    cycle(client)
    assert queued_at_fetch == {FALL: [], WINTER: [EMAIL]}
    assert len(outbox.sent) == 2


def test_failed_term_does_not_hold_back_the_other(tmp_path, outbox):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01")}})
    fall = watch(client, EMAIL, CHEM, "C01")
    winter = watch(client, EMAIL, CHEM, "C05", WINTER)

    def on_fetch(term_id):
        if term_id == WINTER:
            raise TimeoutError

    client.fetcher.on_fetch = on_fetch
    cycle(client)
    assert len(outbox.sent) == 1
    assert statuses(client) == {fall: "notified", winter: "pending"}


def test_crash_in_the_check_still_sends_what_was_found(tmp_path, outbox, monkeypatch):
    client = make_client(
        tmp_path, {FALL: {CHEM: sections("C01")}, WINTER: {CHEM: sections("C05")}}
    )
    fall = watch(client, EMAIL, CHEM, "C01")
    watch(client, EMAIL, CHEM, "C05", WINTER)
    circuit_checks = iter([False])
    monkeypatch.setattr(
        email_utils, "is_smtp_circuit_open", lambda: next(circuit_checks)
    )
    with pytest.raises((StopIteration, RuntimeError)):
        client._check_watched_courses()
    run_workers(client)
    assert len(outbox.sent) == 1
    assert statuses(client)[fall] == "notified"


def test_very_large_group_names_every_section(tmp_path, outbox):
    names = [f"C{n:02}" for n in range(1, 61)]
    client = make_client(
        tmp_path, {FALL: {CHEM: sections(*names[:50]), MATH: sections(*names[50:])}}
    )
    for name in names:
        watch(client, EMAIL, CHEM if name in names[:50] else MATH, name)
    cycle(client)

    [email] = outbox.sent
    assert "60 sections open" in email["subject"]
    # After the hidden preview line. The short lists have no-break spaces.
    html = email["html"].split("</div>", 1)[1].replace("\u00a0", " ")
    for body in (email["text"], html):
        for name in names:
            assert len(re.findall(rf"LEC {name}\b", body)) == 1
        assert body.count("Teacher ") == email_utils.MAX_DETAILED_SECTIONS
        assert body.count("criteria.jsp") == 2
    assert len(email["html"]) < 100_000
    assert set(statuses(client).values()) == {"notified"}


@pytest.mark.parametrize("failure", [False, OSError("connection lost")])
def test_failure_backs_off_and_retries_the_whole_group(tmp_path, outbox, failure):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01", "C02")}})
    ids = [watch(client, EMAIL, CHEM, s) for s in ("C01", "C02")]
    outbox.result = failure
    cycle(client)
    for request_id in ids:
        row = rows(client)[request_id]
        assert (row["status"], row["notify_fail_count"]) == ("pending", 1)
        assert row["last_notify_attempt_at"]
    assert not client._in_flight_req_ids

    outbox.result = True
    cycle(client)
    assert outbox.sent == []  # still backing off

    expire_backoff(client)
    cycle(client)
    [email] = outbox.sent
    assert email["subject"].startswith(f"2 sections open in {CHEM} (")
    assert all(
        (row["status"], row["notify_fail_count"]) == ("notified", 0)
        for row in rows(client).values()
    )


def test_requests_in_flight_or_backing_off_are_left_out(tmp_path, outbox):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01", "C02", "C03", "C04")}})
    in_flight, backing_off, *ready = (
        watch(client, EMAIL, CHEM, s) for s in ("C01", "C02", "C03", "C04")
    )
    client._in_flight_req_ids.add(in_flight)
    client.storage.record_notify_attempt(backing_off, success=False)
    cycle(client)

    [email] = outbox.sent
    assert "2 sections open" in email["subject"]
    assert "LEC C01" not in email["text"]
    assert "LEC C02" not in email["text"]
    assert statuses(client) == {
        in_flight: "pending",
        backing_off: "pending",
        **dict.fromkeys(ready, "notified"),
    }
    assert client._in_flight_req_ids == {in_flight}


def test_gives_up_on_one_request_without_affecting_the_others(tmp_path, outbox):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01", "C02")}})
    worn_out, fresh = (watch(client, EMAIL, CHEM, s) for s in ("C01", "C02"))
    for _ in range(NOTIFY_MAX_ATTEMPTS):
        client.storage.record_notify_attempt(worn_out, success=False)
    cycle(client)
    assert statuses(client) == {worn_out: "error", fresh: "notified"}


@pytest.mark.parametrize("section_in_batch", [False, True])
def test_watching_again_starts_without_the_earlier_failures(
    tmp_path, outbox, section_in_batch
):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01")}})
    request_id = watch(client, EMAIL, CHEM, "C01")
    for _ in range(NOTIFY_MAX_ATTEMPTS):
        client.storage.record_notify_attempt(request_id, success=False)
    cycle(client)
    assert statuses(client) == {request_id: "error"}

    if section_in_batch:
        section = {"section_key": f"{CHEM}-C01", "section_display": "LEC C01"}
        client.storage.add_or_update_batch_requests(EMAIL, FALL, CHEM, [section])
    else:
        assert watch(client, EMAIL, CHEM, "C01") == request_id
    cycle(client)
    assert statuses(client) == {request_id: "notified"}
    assert len(outbox.sent) == 1


def test_bad_recipient_ends_every_request_in_the_group(tmp_path, outbox):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01", "C02", "C03")}})
    mine = [watch(client, EMAIL, CHEM, s) for s in ("C01", "C02")]
    theirs = watch(client, OTHER, CHEM, "C03")
    outbox.before_send = lambda email: setattr(
        outbox, "result", "bad recipient" if email == EMAIL else True
    )
    cycle(client)
    assert statuses(client) == {**dict.fromkeys(mine, "error"), theirs: "notified"}
    assert not client._in_flight_req_ids


def test_open_circuit_queues_nothing(tmp_path, outbox, monkeypatch):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01", "C02")}})
    ids = [watch(client, EMAIL, CHEM, s) for s in ("C01", "C02")]
    monkeypatch.setattr(email_utils, "is_smtp_circuit_open", lambda: True)
    client._check_watched_courses()
    assert client.notification_queue.empty()
    assert not client._in_flight_req_ids
    assert statuses(client) == dict.fromkeys(ids, "pending")


def test_no_duplicates_with_several_workers_and_overlapping_checks(tmp_path, outbox):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01", "C02", "C03")}})
    emails = [f"student{n}@example.com" for n in range(12)]
    for email in emails:
        for section in ("C01", "C02", "C03"):
            watch(client, email, CHEM, section)
    # Keep the workers busy until a second check has run over the same requests
    checked_again = threading.Event()
    outbox.before_send = lambda email: checked_again.wait(10)

    client._check_watched_courses()
    workers = threading.Thread(target=run_workers, args=(client, 4))
    workers.start()
    client._check_watched_courses()
    checked_again.set()
    workers.join(timeout=10)
    cycle(client, workers=4)

    assert sorted(e["email"] for e in outbox.sent) == sorted(emails)
    assert set(statuses(client).values()) == {"notified"}


def test_check_that_read_old_data_does_not_send_again(tmp_path, outbox):
    """A worker can finish while the checker is still holding its list of requests."""
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01", "C02")}})
    for section in ("C01", "C02"):
        watch(client, EMAIL, CHEM, section)
    client._check_watched_courses()
    client.fetcher.on_fetch = lambda term_id: run_workers(client)
    client._check_watched_courses()
    client.fetcher.on_fetch = lambda term_id: None
    run_workers(client)
    assert len(outbox.sent) == 1


def test_stopping_cancels_alerts_that_are_already_queued(tmp_path, outbox):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01", "C02")}})
    for section in ("C01", "C02"):
        watch(client, EMAIL, CHEM, section)
    client._check_watched_courses()
    assert client.storage.stop_pending_watches(lambda email: email == EMAIL) == 2
    run_workers(client)
    assert outbox.sent == []
    assert set(statuses(client).values()) == {"cancelled"}
    assert not client._in_flight_req_ids


def test_cancelling_one_queued_request_drops_only_that_one(tmp_path, outbox):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01", "C02")}})
    cancelled, kept = (watch(client, EMAIL, CHEM, s) for s in ("C01", "C02"))
    client._check_watched_courses()
    client.storage.cancel_request(EMAIL, cancelled)
    run_workers(client)
    [email] = outbox.sent
    assert email["subject"].startswith(f"{CHEM} LEC C02: 1 seat open (")
    assert "LEC C01" not in email["text"]
    assert statuses(client) == {cancelled: "cancelled", kept: "notified"}


def test_rendering_failure_leaves_requests_pending(tmp_path, outbox, monkeypatch):
    client = make_client(tmp_path, {FALL: {CHEM: sections("C01", "C02")}})
    ids = [watch(client, EMAIL, CHEM, s) for s in ("C01", "C02")]
    monkeypatch.setattr(email_utils, "create_seat_alert", lambda *args: None)
    cycle(client)
    assert statuses(client) == dict.fromkeys(ids, "pending")
    assert not client._in_flight_req_ids
