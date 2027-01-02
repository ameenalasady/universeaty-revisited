"""
Tests for browser notifications about open seats: who gets one, that it is only one, and
that emails and texts don't notice. The push service is a fake one on localhost.
"""

# ruff: noqa: F811 - fixtures are imported and used as arguments

import logging
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import pytest

from timetable_checker import api, email_utils, push_alerts, web_push
from timetable_checker.alert_links import create_stop_token
from timetable_checker.push_alerts import PushAlerts, build_notification
from timetable_checker.web_push import VapidKey

from .alert_helpers import (
    FALL,
    WINTER,
    Outbox,
    expire_backoff,
    make_client,
    run_workers,
    statuses,
    watch,
)
from .push_helpers import FCM, MOZILLA, Browser, new_vapid_secret
from .test_sms_alerts import PHONE, make_sms, twilio  # noqa: F401
from .test_web_push import authority, service  # noqa: F401

STUDENT, OTHER = "student@example.com", "someone.else@example.com"
COURSE, ENGLISH = "COMPSCI 1JC3", "ENGLISH 1F03"


@pytest.fixture
def clock(monkeypatch):
    """Lets time pass for the notifications. Everything else goes on as usual."""
    clock = SimpleNamespace(passed=0.0, time=time.time)
    clock.monotonic = lambda: time.monotonic() + clock.passed
    monkeypatch.setattr(push_alerts, "time", clock)
    return clock


@pytest.fixture
def key():
    return VapidKey(new_vapid_secret())


@pytest.fixture
def outbox(monkeypatch):
    outbox = Outbox()
    monkeypatch.setattr(email_utils, "PersistentSmtpSender", outbox)
    return outbox


@pytest.fixture(autouse=True)
def gmail(monkeypatch):
    """The only provider, so that emails stop when it is paused."""
    provider = email_utils._Provider("Gmail", "", 1, None, None, None, True)
    monkeypatch.setattr(email_utils, "_providers", [provider])
    return provider


def with_push(client, key):
    client.push = PushAlerts(client.db_path, key)
    client.push._next_clean_up = float("inf")
    client.courses = {FALL: [COURSE, ENGLISH], WINTER: [COURSE]}
    return client


@pytest.fixture
def client(tmp_path, service, clock, key, outbox):
    """All sections are full. Emails and notifications are sent by run_cycle()."""
    seats = {
        FALL: {COURSE: dict.fromkeys(("C01", "C02", "C03"), 0), ENGLISH: {"C01": 0}},
        WINTER: {COURSE: {"C01": 0}},
    }
    return with_push(make_client(tmp_path, seats), key)


def restart(client, tmp_path, key):
    """A new process with the same database."""
    return with_push(make_client(tmp_path, client.fetcher.seats), key)


def set_seats(client, seats, *sections, course=COURSE, term=FALL):
    for section in sections:
        client.fetcher.seats[term][course][section] = seats


def send_pushes(client):
    push = client.push
    while any(a.due <= push_alerts.time.monotonic() for a in push._waiting.values()):
        push._send_alert(*push._next())


def run_cycle(client):
    client._check_watched_courses()
    send_pushes(client)
    run_workers(client)


@pytest.fixture
def http(client, monkeypatch):
    """The API with this client."""
    monkeypatch.setattr(api, "client", client)
    monkeypatch.setattr(api, "EMAIL_PASSWORD", "x")
    monkeypatch.setattr(api, "EMAIL_SENDER", "x@example.com")
    monkeypatch.setattr(api.limiter, "enabled", False)
    api.limiter.reset()
    with api.app.test_client() as test_client:
        yield test_client
    api.limiter.reset()


def ask(http, section="C01", email=STUDENT, browser=None, course=COURSE, **more):
    body = {
        "email": email,
        "term_id": FALL,
        "course_code": course,
        "section_key": f"{course}-{section}",
        **more,
    }
    if browser:
        body["push"] = browser.subscription
    return http.post("/watch", json=body)


def ask_for_all(http, sections, email=STUDENT, browser=None):
    keys = [f"{COURSE}-{section}" for section in sections]
    body = {"email": email, "term_id": FALL, "course_code": COURSE}
    if browser:
        body["push"] = browser.subscription
    return http.post("/watch/batch", json={**body, "section_keys": keys})


def sign_in(http, email=STUDENT):
    token = jwt.encode({"sub": email, "exp": 4102444800}, api.JWT_SECRET_KEY, "HS256")
    http.set_cookie("session", token)


def manage(http, browser, enabled=None):
    body = {"subscription": browser.subscription}
    if enabled is not None:
        body["enabled"] = enabled
    response = http.post("/user/push", json=body)
    assert response.status_code == 200, response.text
    return response.json["request_ids"]


def tables(client):
    """How many devices and links there are."""
    with closing(sqlite3.connect(client.db_path)) as conn:
        return tuple(
            conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("push_devices", "push_watches")
        )


def pause_emails(gmail, outbox):
    gmail.circuit.record_sending_limit()


def reach_limit(gmail, outbox):
    outbox.result = False
    outbox.before_send = lambda email: gmail.circuit.record_sending_limit()


def fail(gmail, outbox):
    outbox.result = False


def lose_connection(gmail, outbox):
    outbox.result = OSError("down")


def resume_emails(client, gmail, outbox):
    outbox.result, outbox.before_send = True, lambda email: None
    gmail.circuit.record_success()
    expire_backoff(client)


# --- Wording ---


def opening(section="C01", seats=1, course=COURSE, term=FALL):
    return {
        "request_id": 1,
        "term_id": term,
        "course_code": course,
        "section_key": f"{course}-{section}",
        "section_display": f"LEC {section}",
        "open_seats": seats,
    }


def test_one_section():
    assert build_notification([opening()]) == {
        "title": "COMPSCI 1JC3 LEC C01",
        "body": "1 seat open",
        "url": "/?term=3202630&course=COMPSCI+1JC3",
        "tag": "3202630 COMPSCI 1JC3-C01",
    }
    assert build_notification([opening(seats=12)])["body"] == "12 seats open"


def test_several_sections():
    assert build_notification([opening(), opening("C02", 3)]) == {
        "title": "2 sections open",
        "body": "COMPSCI 1JC3 LEC C01: 1 seat\nCOMPSCI 1JC3 LEC C02: 3 seats",
        "url": "/?term=3202630&course=COMPSCI+1JC3",
    }
    for other in (opening(course=ENGLISH), opening(term=WINTER)):
        assert build_notification([opening(), other])["url"] == "/?view=manage"


@pytest.mark.parametrize(("count", "last"), [(4, "C04: 1 seat"), (9, "and 6 more")])
def test_many_sections(count, last):
    sections = [opening(f"C0{i}") for i in range(1, count + 1)]
    message = build_notification(sections)
    lines = message["body"].split("\n")
    assert message["title"] == f"{count} sections open"
    assert len(lines) == 4 and lines[-1].endswith(last)


def test_section_on_two_addresses():
    assert build_notification([opening(), opening()])["title"] == "COMPSCI 1JC3 LEC C01"


# --- With the email ---


def test_email_and_notification(client, http, service, outbox):
    browser = Browser()
    assert ask(http, browser=browser).status_code == 201
    run_cycle(client)
    assert not service.received and not outbox.sent
    set_seats(client, 2, "C01")
    run_cycle(client)
    assert statuses(client) == {1: "notified"}
    [message] = service.messages(browser)
    assert (message["title"], message["body"]) == (
        "COMPSCI 1JC3 LEC C01",
        "2 seats open",
    )
    assert abs(message["time"] / 1000 - time.time()) < 10
    assert len(outbox.sent) == 1
    for _ in range(3):
        run_cycle(client)
    assert len(service.received) == len(outbox.sent) == 1


@pytest.mark.parametrize("stop", [pause_emails, reach_limit, fail, lose_connection])
def test_notification_now_and_the_email_later(
    client, http, service, outbox, gmail, tmp_path, key, stop
):
    browser = Browser()
    ask(http, browser=browser)
    stop(gmail, outbox)
    set_seats(client, 1, "C01")
    for _ in range(3):
        run_cycle(client)
        expire_backoff(client)
    client = restart(client, tmp_path, key)
    for seats in (1, 0, 1):
        set_seats(client, seats, "C01")
        run_cycle(client)
        expire_backoff(client)
    assert statuses(client) == {1: "pending"} and not outbox.sent
    assert len(service.messages(browser)) == 1

    resume_emails(client, gmail, outbox)
    run_cycle(client)
    assert statuses(client) == {1: "notified"} and len(outbox.sent) == 1
    assert len(service.received) == 1


def test_notification_does_not_wait_for_the_email(client, http, service):
    ask(http, browser=Browser())
    set_seats(client, 1, "C01")
    client._check_watched_courses()
    send_pushes(client)
    assert len(service.received) == 1 and client.notification_queue.qsize() == 1


@pytest.mark.parametrize("order", ["email first", "notification first"])
def test_address_that_does_not_exist(client, http, service, outbox, order):
    """The email ends the watch with an error, but the seat is still open."""
    outbox.result = "bad recipient"
    ask(http, browser=Browser())
    set_seats(client, 1, "C01")
    client._check_watched_courses()
    if order == "email first":
        run_workers(client)
        assert statuses(client) == {1: "error"}
    send_pushes(client)
    run_cycle(client)
    assert len(service.received) == 1 and statuses(client) == {1: "error"}


def sent(client, outbox, twilio):
    """Everything that emails and texts leave behind, without their links and times."""
    emails = [(m["email"], m["subject"].split(" (")[0]) for m in outbox.sent]
    return emails, [text["Body"] for text in twilio.texts], statuses(client)


@pytest.mark.parametrize("stop", [None, pause_emails, fail])
@pytest.mark.parametrize("answer", [201, 410, 500, "closed"])
def test_emails_and_texts_are_the_same(
    client, service, outbox, gmail, tmp_path, key, twilio, stop, answer
):
    """With and without notifications, and whatever becomes of those."""
    results = []
    service.answer = answer
    for name in ("without", "with"):
        folder = tmp_path / name
        folder.mkdir()
        seats = {FALL: {COURSE: {"C01": 1, "C02": 2, "C03": 0}}}
        one = make_client(folder, seats)
        one.sms = make_sms(one.db_path)
        if name == "with":
            with_push(one, key)
        for email, section, phone in (
            (STUDENT, "C01", PHONE),
            (STUDENT, "C02", None),
            (OTHER, "C02", None),
            (OTHER, "C03", PHONE),
        ):
            watch(one, email, COURSE, section, phone=phone)
            if name == "with":
                one.push.turn_on(email, Browser().device)
        outbox.sent.clear()
        twilio.texts.clear()
        resume_emails(one, gmail, outbox)
        if stop:
            stop(gmail, outbox)
        for _ in range(2):
            run_cycle(one)
            while not one.sms._queue.empty():
                one.sms._send_alert(*one.sms._queue.get())
        results.append(sent(one, outbox, twilio))
    assert results[0] == results[1]
    assert results[0][1]  # the texts
    assert service.received or answer == "closed"


# --- One for several sections ---


@pytest.mark.parametrize("group_size", [1, 40])
def test_sections_that_open_together(client, http, service, outbox, group_size):
    phone, laptop = Browser(), Browser(MOZILLA)
    ask(http, "C01", browser=phone)
    ask(http, "C02", browser=laptop)
    ask(http, "C01", browser=phone, course=ENGLISH)
    ask(http, "C03", browser=phone)
    set_seats(client, 1, "C01", "C02")
    set_seats(client, 4, "C01", course=ENGLISH)
    with patch(
        "timetable_checker.timetable_client.FETCH_DETAILS_GROUP_SIZE", group_size
    ):
        run_cycle(client)
    [message] = service.messages(phone)
    assert message["title"] == "2 sections open"
    assert set(message["body"].split("\n")) == {
        "COMPSCI 1JC3 LEC C01: 1 seat",
        "ENGLISH 1F03 LEC C01: 4 seats",
    }
    [message] = service.messages(laptop)
    assert message["title"] == "COMPSCI 1JC3 LEC C02"
    assert len(outbox.sent) == 1


def test_all_sections_at_once(client, http, service):
    browser = Browser()
    assert ask_for_all(http, ("C01", "C02", "C03"), browser=browser).status_code == 201
    set_seats(client, 1, "C01", "C02", "C03")
    run_cycle(client)
    [message] = service.messages(browser)
    assert message["title"] == "3 sections open"


def test_openings_one_after_another(client, http, service, outbox, gmail):
    browser = Browser()
    ask_for_all(http, ("C01", "C02"), browser=browser)
    pause_emails(gmail, outbox)
    for section in ("C01", "C02"):
        set_seats(client, 1, section)
        run_cycle(client)
    titles = [message["title"] for message in service.messages(browser)]
    assert titles == ["COMPSCI 1JC3 LEC C01", "COMPSCI 1JC3 LEC C02"]


def test_cycle_that_stops_early(client, http, service):
    browser = Browser()
    ask(http, browser=browser)
    set_seats(client, 1, "C01")
    with patch.object(push_alerts.PushBatch, "send_ready") as send_ready:
        client._check_watched_courses()
        assert send_ready.call_args.args == (float("inf"),)


def test_same_device_with_two_addresses(client, http, service, outbox):
    browser = Browser()
    for email in (STUDENT, OTHER):
        ask(http, email=email, browser=browser)
    assert tables(client) == (1, 2)
    sign_in(http, OTHER)
    assert manage(http, browser) == [2]
    assert manage(http, browser, False) == []
    assert tables(client) == (1, 1)
    manage(http, browser, True)
    set_seats(client, 1, "C01")
    run_cycle(client)
    [message] = service.messages(browser)
    assert message["title"] == "COMPSCI 1JC3 LEC C01"
    assert len(outbox.sent) == 2


# --- Who gets one ---


PENDING_HINT = " To notify this device, use the Manage page."


@pytest.mark.parametrize("owner_has_push", [True, False])
@pytest.mark.parametrize("batch", [True, False])
def test_typing_an_address_gives_no_access(
    client, http, service, owner_has_push, batch
):
    """Someone asks for a section that is already watched with someone else's address."""
    owner, visitor = Browser(), Browser()
    ask(http, browser=owner if owner_has_push else None)
    before = tables(client)
    if batch:
        response = ask_for_all(http, ("C01",), browser=visitor)
        assert response.json["request_ids"] == []
        message = response.json["details"][0]
    else:
        response = ask(http, browser=visitor)
        assert response.status_code == 409
        message = response.json["error"]
    # Nothing says whether another device is notified
    assert message == (
        "You already have an active pending watch request (ID: 1) for COMPSCI 1JC3 "
        f"LEC C01.{PENDING_HINT}"
    )
    assert tables(client) == before
    set_seats(client, 1, "C01")
    run_cycle(client)
    assert not service.messages(visitor)
    assert len(service.messages(owner)) == owner_has_push


@pytest.mark.parametrize("end", ["notified", "cancelled"])
def test_watch_that_someone_else_added(client, http, service, end):
    """Their device gets what they asked for, but nothing after the owner asks again."""
    owner, visitor = Browser(), Browser()
    ask(http, browser=visitor)
    if end == "notified":
        set_seats(client, 1, "C01")
        run_cycle(client)
        set_seats(client, 0, "C01")
    else:
        client.storage.cancel_request(STUDENT, 1)
    count = len(service.messages(visitor))
    assert count == (end == "notified")
    ask(http, browser=owner)
    set_seats(client, 1, "C01")
    run_cycle(client)
    assert len(service.messages(visitor)) == count
    assert len(service.messages(owner)) == 1


def test_manage_page_needs_a_session(client, http):
    browser = Browser()
    ask(http, browser=browser)
    for enabled in (True, False, None):
        body = {"subscription": browser.subscription, "enabled": enabled}
        assert http.post("/user/push", json=body).status_code == 401
    http.set_cookie("session", create_stop_token(STUDENT))
    assert http.post("/user/push", json=body).status_code == 401
    assert tables(client) == (1, 1)


def test_manage_page(client, http, service, outbox):
    phone, laptop = Browser(), Browser()
    ask(http, "C01", browser=phone)
    ask(http, "C02")
    ask(http, "C03")
    ask(http, "C01", email=OTHER)
    client.storage.cancel_request(STUDENT, 3)
    sign_in(http)
    assert manage(http, phone) == [1] and manage(http, laptop) == []
    assert manage(http, laptop, True) == [1, 2]
    assert manage(http, phone) == [1]
    assert manage(http, phone, True) == [1, 2]
    assert manage(http, phone, False) == []
    assert manage(http, laptop) == [1, 2] and tables(client) == (1, 2)
    set_seats(client, 1, "C01", "C02")
    run_cycle(client)
    assert not service.messages(phone)
    assert service.messages(laptop)[0]["title"] == "2 sections open"
    assert manage(http, laptop) == []  # they are over


def test_turning_on_again_does_not_repeat_one(client, http, service, outbox, gmail):
    browser = Browser()
    ask(http, browser=browser)
    pause_emails(gmail, outbox)
    set_seats(client, 1, "C01")
    run_cycle(client)
    sign_in(http)
    assert manage(http, browser, True) == [1]
    run_cycle(client)
    assert len(service.received) == 1


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {},
        {"subscription": None, "enabled": True},
        {"subscription": {"endpoint": "https://example.com/x"}, "enabled": True},
        {"subscription": Browser().subscription, "enabled": "yes"},
        {"subscription": Browser("localhost").subscription, "enabled": True},
    ],
)
def test_manage_page_with_bad_requests(client, http, body):
    sign_in(http)
    ask(http)
    response = http.post("/user/push", json=body)
    assert response.status_code == 400
    assert response.json == {"error": "This device can't be notified."}
    assert tables(client) == (0, 0)


def test_most_devices_per_watch(client, http, service):
    """One more ends the oldest, which is most likely not used any more."""
    browsers = [Browser() for _ in range(7)]
    ask(http, browser=browsers[0])
    sign_in(http)
    for browser in browsers[1:]:
        assert manage(http, browser, True) == [1]
    assert tables(client) == (5, 5)
    set_seats(client, 1, "C01")
    run_cycle(client)
    assert [len(service.messages(b)) for b in browsers] == [0, 0, 1, 1, 1, 1, 1]


# --- No notification ---


def cancel(client, http):
    sign_in(http)
    assert http.delete("/user/watches/1").status_code == 200


def use_stop_link(client, http):
    url = f"/alerts/stop?token={create_stop_token(STUDENT)}"
    assert http.post(url).status_code == 200


def turn_off(client, http, browser):
    sign_in(http)
    manage(http, browser, False)


@pytest.mark.parametrize("end", [cancel, use_stop_link, turn_off])
@pytest.mark.parametrize("when", ["before", "queued", "email sent", "waiting"])
def test_stopped_by_the_person(client, http, service, clock, end, when):
    browser = Browser()
    ask(http, browser=browser)
    if when != "before":
        set_seats(client, 1, "C01")
        client._check_watched_courses()
    if when == "email sent":
        run_workers(client)
        assert statuses(client) == {1: "notified"}
    if when == "waiting":
        service.answer = 503
        send_pushes(client)
        assert len(service.received) == 1
        service.answer = 201
    end(client, http, *([browser] if end is turn_off else []))
    assert tables(client) == (0, 0)  # nothing is kept
    set_seats(client, 1, "C01")
    clock.passed += 60
    run_cycle(client)
    assert len(service.received) == (when == "waiting")


def test_finished_term(client, http, service):
    browser = Browser()
    ask(http, browser=browser)
    set_seats(client, 1, "C01")
    with patch.object(client, "_finished_term_ids", lambda: {FALL}):
        run_cycle(client)
    assert not service.received


def test_waited_too_long(client, http, service, clock):
    ask(http, browser=Browser())
    set_seats(client, 1, "C01")
    client._check_watched_courses()
    clock.passed += push_alerts.MAX_AGE_SECONDS
    send_pushes(client)
    assert not service.received


# --- Watching again ---


@pytest.mark.parametrize("end", ["notified", "cancelled", "pending"])
def test_watching_again_allows_another(client, http, service, outbox, gmail, end):
    browser = Browser()
    ask(http, browser=browser)
    if end == "pending":
        pause_emails(gmail, outbox)
    set_seats(client, 1, "C01")
    run_cycle(client)
    if end == "cancelled":
        client.storage.cancel_request(STUDENT, 1)
    set_seats(client, 0, "C01")
    run_cycle(client)
    response = ask(http, browser=browser)
    assert response.status_code == 200
    if end == "pending":
        assert response.json["message"] == (
            "Your watch request (ID: 1) for COMPSCI 1JC3 LEC C01 notifies this "
            "device again."
        )
    set_seats(client, 1, "C01")
    for _ in range(3):
        run_cycle(client)
    assert len(service.messages(browser)) == 2


def test_watching_again_on_another_device(client, http, service):
    """Or without notifications."""
    phone, laptop = Browser(), Browser()
    for browser in (phone, laptop, None):
        ask(http, browser=browser)
        set_seats(client, 1, "C01")
        run_cycle(client)
        set_seats(client, 0, "C01")
    assert len(service.messages(phone)) == len(service.messages(laptop)) == 1
    assert len(service.received) == 2


def test_asking_twice_changes_nothing(client, http, service):
    browser = Browser()
    ask(http, browser=browser)
    response = ask(http, browser=browser)
    assert response.status_code == 409
    assert response.json["error"].endswith("for COMPSCI 1JC3 LEC C01.")
    assert tables(client) == (1, 1)


def test_number_and_notification(client, http, service, twilio):
    client.sms = make_sms(client.db_path)
    browser = Browser()
    ask(http, browser=browser)
    message = ask(http, browser=Browser(), phone=PHONE).json["message"]
    assert message.endswith(f"now sends texts too.{PENDING_HINT}")
    message = ask(http, "C02", browser=browser, phone=PHONE).json["message"]
    assert message.startswith("Successfully added") and message.endswith("C02.")


# --- Answers of the push service ---


@pytest.mark.parametrize("status", [404, 410])
def test_subscription_that_ended(client, http, service, outbox, gmail, status):
    old, new = Browser(), Browser()
    ask_for_all(http, ("C01", "C02"), browser=old)
    sign_in(http)
    manage(http, new, True)
    service.answers[old.path] = status
    pause_emails(gmail, outbox)
    set_seats(client, 1, "C01")
    run_cycle(client)
    assert tables(client) == (1, 2)
    set_seats(client, 1, "C02")
    run_cycle(client)
    assert len(service.messages(old)) == 1 and len(service.messages(new)) == 2
    assert statuses(client) == {1: "pending", 2: "pending"}


@pytest.mark.parametrize("answer", [429, 500, 503, "closed"])
@pytest.mark.parametrize("emails", ["sent", "paused"])
def test_tries_again(client, http, service, outbox, gmail, clock, answer, emails):
    """Whether or not the watch is over in the meantime."""
    browser = Browser()
    ask(http, browser=browser)
    if emails == "paused":
        pause_emails(gmail, outbox)
    service.answer = answer
    set_seats(client, 1, "C01")
    run_cycle(client)
    tries = len(service.connections)
    clock.passed += 29
    set_seats(client, 2, "C01")
    run_cycle(client)
    assert len(service.connections) == tries == 1  # not yet
    service.answer = 201
    # After no connection the whole service is left alone for a while
    clock.passed += 2 if answer != "closed" else 32
    for _ in range(2):
        run_cycle(client)
        clock.passed += 200
    message = service.messages(browser)[-1]
    # A later check has newer numbers, if there was one
    assert message["body"] == ("2 seats open" if emails == "paused" else "1 seat open")
    assert len(service.connections) == 2


@pytest.mark.parametrize("emails", ["sent", "paused"])
def test_gives_up(client, http, service, outbox, gmail, clock, emails):
    ask(http, browser=Browser())
    if emails == "paused":
        pause_emails(gmail, outbox)
    service.answer = 503
    set_seats(client, 1, "C01")
    times = []
    for second in range(0, 3600, 15):
        before = len(service.received)
        run_cycle(client)
        if len(service.received) > before:
            times.append(second)
        clock.passed += 15
    assert times == [0, 30, 150, 450]
    assert not client.push._waiting


@pytest.mark.parametrize(
    ("value", "expected"), [("200", [0, 200]), ("5", [0, 30]), ("700", [0])]
)
def test_retry_after_is_respected(client, http, service, clock, value, expected):
    ask(http, browser=Browser())
    service.answer, service.headers = [429, 201], {"Retry-After": value}
    set_seats(client, 1, "C01")
    times = []
    for second in range(0, 1000, 10):
        before = len(service.received)
        run_cycle(client)
        if len(service.received) > before:
            times.append(second)
        clock.passed += 10
    assert times == expected


@pytest.mark.parametrize("answer", ["hang", "drop", 400, 401, 403, 413, 302])
def test_not_repeated(client, http, service, outbox, gmail, tmp_path, key, answer):
    """It may have arrived, or won't work the next time either."""
    ask(http, browser=Browser())
    pause_emails(gmail, outbox)
    service.answer = answer
    set_seats(client, 1, "C01")
    with patch.object(web_push, "TIMEOUT_SECONDS", (0.3, 0.3)):
        run_cycle(client)
    service.answer = 201
    run_cycle(client)
    client = restart(client, tmp_path, key)
    run_cycle(client)
    assert len(service.received) == 1 and tables(client) == (1, 1)


def test_service_that_hangs_is_left_alone(client, http, service, outbox, clock):
    """Each of its devices would take up a thread for 10 seconds."""
    mozilla, chrome = [Browser(MOZILLA) for _ in range(6)], Browser(FCM)
    ask(http, browser=mozilla[0])
    sign_in(http)
    with patch(
        "timetable_checker.request_storage.RequestStorage.MAX_DEVICES_PER_WATCH", 9
    ):
        for browser in (*mozilla[1:], chrome):
            manage(http, browser, True)
    service.answers = {browser.path: "hang" for browser in mozilla}
    set_seats(client, 1, "C01")
    with patch.object(web_push, "TIMEOUT_SECONDS", (0.3, 0.3)):
        run_cycle(client)
    assert len(service.messages(chrome)) == 1
    assert sum(len(service.messages(browser)) for browser in mozilla) == 1
    service.answers = {}
    clock.passed += 61
    send_pushes(client)
    assert [len(service.messages(browser)) for browser in mozilla] == [1] * 6


# --- Threads and restarts ---


def test_slow_service_holds_nothing_up(client, http, service, outbox):
    """Neither the checks, nor the emails, nor another request."""
    service.answer = "hang"
    for section in ("C01", "C02"):
        ask(http, section, browser=Browser())
    client.push._next_clean_up = 0
    client.push.start()
    started = time.monotonic()
    set_seats(client, 1, "C01", "C02")
    client._check_watched_courses()
    run_workers(client)
    assert http.get("/push").status_code == 200
    assert len(outbox.sent) == 1
    assert time.monotonic() - started < 3
    service.released.set()
    client.push.stop()
    assert not any(thread.is_alive() for thread in client.push._threads)


def test_threads_send_what_is_due_before_they_stop(client, http, service):
    browsers = [Browser() for _ in range(20)]
    for i, browser in enumerate(browsers):
        ask(http, email=f"student{i}@example.com", browser=browser)
    client.push._next_clean_up = 0
    client.push.start()
    set_seats(client, 1, "C01")
    client._check_watched_courses()
    client.push.stop()
    assert [len(service.messages(b)) for b in browsers] == [1] * 20


def test_threads_wake_up_for_another_try(client, http, service, monkeypatch):
    monkeypatch.setattr(push_alerts, "RETRY_SECONDS", (0.2, 0.2))
    service.answer = [503, 503, 201]
    ask(http, browser=Browser())
    client.push._next_clean_up = 0
    client.push.start()
    set_seats(client, 1, "C01")
    client._check_watched_courses()
    give_up_at = time.monotonic() + 5
    while len(service.received) < 3 and time.monotonic() < give_up_at:
        time.sleep(0.02)
    client.push.stop()
    assert len(service.received) == 3


def test_threads_survive_an_error(client, http, service, caplog):
    client.push.start()
    with patch.object(client.push._storage, "reserve", side_effect=sqlite3.Error("x")):
        for device_id in range(1, 9):
            client.push.alert(device_id, [opening()])
        give_up_at = time.monotonic() + 5
        while client.push._waiting and time.monotonic() < give_up_at:
            time.sleep(0.02)
        time.sleep(0.1)
    browser = Browser()
    ask(http, browser=browser)
    set_seats(client, 1, "C01")
    client._check_watched_courses()
    client.push.stop()
    assert len(service.messages(browser)) == 1


def test_competing_senders(client, http, service, outbox, gmail, tmp_path, key):
    """Two instances, which stand in for two processes, with several threads each."""
    browsers = [Browser() for _ in range(3)]
    sign_in(http)
    ask_for_all(http, ("C01", "C02"))
    for browser in browsers:
        manage(http, browser, True)
    pause_emails(gmail, outbox)
    set_seats(client, 1, "C01", "C02")
    clients = [client, restart(client, tmp_path, key)]
    tasks = []
    for _ in range(4):
        for one in clients:
            one._check_watched_courses()
            while one.push._waiting:
                tasks.append((one.push, one.push._next()))
    assert len(tasks) == 24
    start = threading.Barrier(len(tasks))

    def send(push, task):
        start.wait()
        push._send_alert(*task)

    threads = [threading.Thread(target=send, args=task) for task in tasks]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for browser in browsers:
        [message] = service.messages(browser)
        assert message["title"] == "2 sections open"


def test_crash_while_sending(client, http, service, outbox, gmail, tmp_path, key):
    ask(http, browser=Browser())
    pause_emails(gmail, outbox)
    set_seats(client, 1, "C01")
    with (
        patch.object(web_push, "send", side_effect=SystemExit),
        pytest.raises(SystemExit),
    ):
        run_cycle(client)
    client = restart(client, tmp_path, key)
    run_cycle(client)
    assert not service.received


def test_restart_before_it_is_sent(client, http, service, tmp_path, key):
    ask(http, browser=Browser())
    set_seats(client, 1, "C01")
    client._check_watched_courses()
    client = restart(client, tmp_path, key)
    run_cycle(client)
    assert len(service.received) == 1 and statuses(client) == {1: "notified"}


def test_error_does_not_stop_the_emails(client, http, outbox, caplog):
    ask(http, browser=Browser())
    set_seats(client, 1, "C01")
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        conn.execute("DROP TABLE push_watches")
    client._check_watched_courses()
    run_workers(client)
    assert statuses(client) == {1: "notified"} and len(outbox.sent) == 1
    assert "Could not read which devices to notify." in caplog.text


# --- Adding a watch ---


@pytest.mark.parametrize("batch", [True, False])
@pytest.mark.parametrize(
    "push",
    [
        "yes",
        5,
        ["x"],
        {"endpoint": "x"},
        Browser("localhost").subscription,
        Browser("fcm.googleapis.com.example.com").subscription,
        {**Browser().subscription, "keys": {"p256dh": "x", "auth": "x"}},
    ],
)
def test_device_that_cannot_be_used(client, http, batch, push):
    """The watch is added anyway."""
    body = {"email": STUDENT, "term_id": FALL, "course_code": COURSE, "push": push}
    if batch:
        keys = {"section_keys": [f"{COURSE}-C01"]}
        response = http.post("/watch/batch", json=body | keys)
    else:
        response = http.post("/watch", json=body | {"section_key": f"{COURSE}-C01"})
    assert response.status_code == 201
    assert response.json["message"].endswith(" This device won't be notified.")
    assert statuses(client) == {1: "pending"} and tables(client) == (0, 0)


@pytest.mark.parametrize("push", [None, False, "", {}])
def test_without_a_device(client, http, push):
    response = ask(http, push=push)
    assert response.status_code == 201 and "device" not in response.text
    assert tables(client) == (0, 0)


def test_limits(client, http, monkeypatch):
    """They count for a device, an address and an IP address. The watches still work."""
    monkeypatch.setattr(api, "PUSH_LIMIT", api.parse_limit("3 per day"))
    monkeypatch.setattr(api, "PUSH_LIMIT_IP", api.parse_limit("6 per day"))
    browser = Browser()

    def refused(ip, **request):
        http.environ_base["REMOTE_ADDR"] = ip
        response = ask(http, **request)
        assert response.status_code in (200, 201)
        client.storage.cancel_request(request["email"], response.json["request_id"])
        return "won't be notified" in response.json["message"]

    emails = [f"{i}@example.com" for i in range(20)]
    # A device
    assert [refused("1.1.1.1", email=emails[i], browser=browser) for i in range(4)] == [
        False,
        False,
        False,
        True,
    ]
    # An address, which others can't be locked out of a watch with
    sign_in(http, emails[0])
    answers = [
        refused(f"2.2.2.{i}", email=emails[0], browser=Browser()) for i in range(3)
    ]
    assert answers == [False, False, True]
    body = {"subscription": Browser().subscription, "enabled": True}
    assert http.post("/user/push", json=body).status_code == 429
    # An IP address. 4 were used above
    answers = [refused("1.1.1.1", email=e, browser=Browser()) for e in emails[10:13]]
    assert answers == [False, False, True]
    assert not refused("3.3.3.3", email=emails[13], browser=Browser())
    assert not refused("1.1.1.1", email=emails[14])


# --- Changes by the browser ---


def change(http, old, new):
    body = {"old_endpoint": old.endpoint, "subscription": new.subscription}
    return http.post("/push/change", json=body)


def test_browser_renews_its_subscription(client, http, service, outbox, gmail):
    old, new = Browser(), Browser()
    ask_for_all(http, ("C01", "C02"), browser=old)
    pause_emails(gmail, outbox)
    set_seats(client, 1, "C01")
    run_cycle(client)
    assert change(http, old, new).status_code == 200
    assert tables(client) == (1, 2)
    set_seats(client, 1, "C02")
    run_cycle(client)
    assert [m["title"] for m in service.messages(old)] == ["COMPSCI 1JC3 LEC C01"]
    assert [m["title"] for m in service.messages(new)] == ["COMPSCI 1JC3 LEC C02"]


def test_new_subscription_is_known_already(client, http, service):
    old, new = Browser(), Browser()
    ask(http, "C01", browser=old)
    ask(http, "C02", browser=new)
    sign_in(http)
    manage(http, new, True)
    change(http, old, new)
    assert tables(client) == (1, 2) and manage(http, new) == [1, 2]
    change(http, new, new)
    assert manage(http, new) == [1, 2]


def test_change_tells_nothing(client, http):
    known, unknown = Browser(), Browser()
    ask(http, browser=known)
    answers = [change(http, old, Browser()) for old in (unknown, known)]
    assert answers[0].status_code == 200 and answers[0].data == answers[1].data
    assert tables(client) == (1, 1)


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {"old_endpoint": None, "subscription": Browser().subscription},
        {"old_endpoint": Browser().endpoint},
        {
            "old_endpoint": Browser().endpoint,
            "subscription": Browser("localhost").subscription,
        },
    ],
)
def test_change_with_bad_requests(client, http, body):
    ask(http, browser=Browser())
    assert http.post("/push/change", json=body).status_code == 400
    assert tables(client) == (1, 1)


# --- Turned off, and privacy ---


def test_turned_off(client, http, service, outbox, caplog):
    """Everything else works as before, also with devices from before."""
    browser = Browser()
    ask(http, "C01", browser=browser)
    client.push = PushAlerts(client.db_path)
    assert http.get("/push").json == {"public_key": None}
    response = ask(http, "C02", browser=browser)
    assert response.status_code == 201
    assert response.json["message"].endswith(" This device won't be notified.")
    assert "device" not in ask(http, "C03").text
    sign_in(http)
    body = {"subscription": browser.subscription, "enabled": True}
    assert http.post("/user/push", json=body).status_code == 503
    client.push.start()
    set_seats(client, 1, "C01", "C02")
    run_cycle(client)
    client.push.stop()
    assert not service.received and not client.push._threads
    assert len(outbox.sent) == 1
    client.storage.cancel_request(STUDENT, 1)
    assert tables(client) == (0, 0)


def test_public_key(client, http, key):
    response = http.get("/push")
    assert response.json == {"public_key": key.public}
    assert response.headers["Cache-Control"] == "public, max-age=60"


def test_endpoints_stay_private(client, http, service, caplog):
    """They are neither logged nor in any answer."""
    caplog.set_level(logging.DEBUG)
    browsers = [Browser() for _ in range(6)]
    answers = [
        ask(http, "C01", browser=browsers[0]),
        ask(http, "C01", browser=browsers[1]),
    ]
    sign_in(http)
    for browser, answer in zip(
        browsers, (201, 410, 503, 403, "drop", 201), strict=True
    ):
        service.answers[browser.path] = answer
        body = {"subscription": browser.subscription, "enabled": True}
        answers.append(http.post("/user/push", json=body))
    answers.append(change(http, browsers[5], Browser()))
    answers.append(http.get("/user/watches"))
    set_seats(client, 1, "C01")
    run_cycle(client)
    said = caplog.text + "".join(answer.text for answer in answers)
    assert "Notification to device" in said
    for browser in browsers:
        keys = browser.subscription["keys"]
        for secret in (browser.path, keys["p256dh"], keys["auth"]):
            assert secret not in said


def test_old_data_is_deleted(client, http, service):
    kept, gone = Browser(), Browser()
    ask(http, "C01", browser=gone)
    ask(http, "C02", browser=kept)
    set_seats(client, 1, "C01")
    run_cycle(client)
    client.push._storage.clean_up()
    assert tables(client) == (2, 2)  # one may still be on its way
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        conn.execute(
            "UPDATE watch_requests SET notified_at = '2026-01-01T00:00:00+00:00' "
            "WHERE id = 1"
        )
    client.push._storage.clean_up()
    with closing(sqlite3.connect(client.db_path)) as conn:
        assert conn.execute("SELECT endpoint FROM push_devices").fetchall() == [
            (kept.endpoint,)
        ]


# --- The database ---


def test_update_and_rollback(client, http, service, tmp_path, key):
    """A database from before, and what the version before does with the new one."""
    ask(http, "C01")
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        conn.execute("DROP TABLE push_devices")
        conn.execute("DROP TABLE push_watches")
    for _ in range(2):  # doing it again changes nothing
        client = restart(client, tmp_path, key)
        api.client = client
        assert statuses(client) == {1: "pending"}
    ask(http, "C02", browser=Browser())
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        # Nothing in the tables that the version before knows is different
        names = {row[1] for row in conn.execute("PRAGMA table_info(watch_requests)")}
        assert not any("push" in name or "device" in name for name in names)
        assert not conn.execute(
            "SELECT * FROM sqlite_master WHERE type IN ('trigger', 'view')"
        ).fetchall()
        # It ends watches and starts them again without the links
        conn.execute("UPDATE watch_requests SET status = 'cancelled' WHERE id = 2")
    client = restart(client, tmp_path, key)
    client.push._storage.clean_up()
    set_seats(client, 1, "C01", "C02")
    run_cycle(client)
    assert not service.received and statuses(client) == {1: "notified", 2: "cancelled"}


def test_ids_of_devices_are_not_used_again(client, http):
    """A notification that is still queued would go to another device."""
    for expected in (1, 2):
        ask(http, browser=Browser())
        assert client.push._storage.waiting() == {1: [expected]}
        client.storage.cancel_request(STUDENT, 1)
