"""
Tests for text message alerts. Twilio is a fake server on localhost; the tests' package
file makes the real one unreachable.
"""

import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs

import jwt
import pytest

from timetable_checker import api, email_utils, sms_storage, twilio_api
from timetable_checker.alert_links import address_id, create_stop_token
from timetable_checker.exceptions import PhoneWatchLimitError
from timetable_checker.phone_numbers import normalize_canadian_number
from timetable_checker.request_storage import RequestStorage
from timetable_checker.sms_alerts import (
    MAX_TEXT_LENGTH,
    SmsAlerts,
    build_alert_text,
)
from timetable_checker.sms_settings import load_sms_settings
from timetable_checker.sms_storage import Balance, Refusal

from .alert_helpers import (
    FALL,
    TERMS,
    WINTER,
    Outbox,
    expire_backoff,
    make_client,
    rows,
    run_workers,
    statuses,
    watch,
)

STUDENT, OTHER = "student@example.com", "someone.else@example.com"
PHONE, OTHER_PHONE = "+14165550123", "+19055550199"
ENV = {
    "TWILIO_ACCOUNT_SID": "AC" + "0" * 32,
    "TWILIO_API_KEY_SID": "SK" + "0" * 32,
    "TWILIO_API_KEY_SECRET": "not-a-real-secret",
    "TWILIO_FROM_NUMBER": "+12895550100",
}
GSM = re.compile(r"[A-Za-z0-9 .,:;()/&'+#*-]*")


class FakeTwilio(ThreadingHTTPServer):
    daemon_threads = True

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            form = {name: values[0] for name, values in parse_qs(body).items()}
            with self.server.lock:
                self.server.requests.append(("POST", self.path, dict(self.headers)))
                self.server.texts.append(form)
            if self.server.delay:
                time.sleep(self.server.delay)
            status, reply = self.server.send_reply
            if status is None:
                self.close_connection = True  # accepted, but the answer is lost
                return
            if status == 201:
                reply = {"sid": f"SM{len(self.server.texts)}", **reply}
            self._reply(status, reply)

        def do_GET(self):
            with self.server.lock:
                self.server.requests.append(("GET", self.path, dict(self.headers)))
            if self.path.endswith("/Balance.json"):
                self._reply(*self.server.balance_reply)
            else:
                self._reply(*self.server.message_reply)

    def __init__(self):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.lock = threading.Lock()
        self.requests, self.texts = [], []
        self.delay = 0
        self.send_reply = (201, {"num_segments": "1", "price": None})
        self.message_reply = (200, {"status": "delivered", "error_code": None})
        self.set_balance("50.00")
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    def set_balance(self, amount):
        self.balance_reply = (200, {"balance": amount, "currency": "USD"})

    def refuse(self, code, status=400):
        # Twilio's own messages contain the phone number
        self.send_reply = (status, {"code": code, "message": f"{PHONE} is no good"})


@pytest.fixture
def twilio():
    server = FakeTwilio()
    with patch.object(
        twilio_api, "API_URL", f"http://127.0.0.1:{server.server_address[1]}"
    ):
        yield server
    server.shutdown()
    server.server_close()


def make_sms(db_path, **limits):
    settings, problems = load_sms_settings({**ENV, **limits})
    assert not problems
    alerts = SmsAlerts(str(db_path), settings)
    alerts.refresh_balance()
    return alerts


def opening(course="COMPSCI 1JC3", section="LEC C01", seats=3, request_id=None):
    return {
        "request_id": request_id,
        "term_id": FALL,
        "course_code": course,
        "section_key": f"{course}-{section}",
        "section_display": section,
        "open_seats": seats,
    }


def whole_database(path):
    with sqlite3.connect(path) as conn:
        return "\n".join(conn.iterdump())


# --- Settings ---


def test_settings_defaults():
    settings, problems = load_sms_settings(ENV)
    assert not problems
    assert (settings.budget, settings.cost_per_text) == (12_000_000, 20_000)
    assert settings.min_balance == 1_000_000
    assert (settings.daily_limit, settings.total_limit) == (3, 15)
    assert (settings.daily_limit_all, settings.watch_limit) == (100, 2)
    assert ENV["TWILIO_API_KEY_SECRET"] not in repr(settings)


def test_not_set_up_is_not_a_problem():
    assert load_sms_settings({"SMS_BUDGET_DOLLARS": "5"}) == (None, [])
    assert load_sms_settings({name: "" for name in ENV}) == (None, [])


@pytest.mark.parametrize(
    "change",
    [
        {"TWILIO_API_KEY_SECRET": ""},
        {"TWILIO_ACCOUNT_SID": "SK" + "0" * 32},
        {"TWILIO_FROM_NUMBER": "+12125550100"},  # New York
        {"SMS_BUDGET_DOLLARS": "twelve"},
        {"SMS_BUDGET_DOLLARS": "inf"},
        {"SMS_COST_DOLLARS": "0"},
        {"SMS_MIN_BALANCE_DOLLARS": "-1"},
        {"SMS_DAILY_LIMIT": "-1"},
        {"SMS_TOTAL_LIMIT": "1.5"},
        {"SMS_DAILY_LIMIT_ALL": "many"},
        {"SMS_WATCH_LIMIT": "-2"},
    ],
)
def test_wrong_settings_turn_texts_off(change):
    settings, problems = load_sms_settings({**ENV, **change})
    assert settings is None
    assert len(problems) == 1 and next(iter(change)) in problems[0]


def test_settings_that_are_gone_are_ignored():
    old = {"SMS_SIGN_IN_LIMIT": "three", "SMS_SIGN_IN_LIMIT_ALL": "-1"}
    settings, problems = load_sms_settings({**ENV, **old})
    assert settings and not problems


# --- Phone numbers ---


@pytest.mark.parametrize(
    "raw",
    ["416 555 0123", "(416) 555-0123", "1-416-555-0123", "+1 416.555.0123", PHONE],
)
def test_canadian_numbers(raw):
    assert normalize_canadian_number(raw) == PHONE


@pytest.mark.parametrize(
    "raw",
    [
        "212 555 0123",  # New York
        "+1 876 555 0123",  # Jamaica
        "+1 800 555 0123",  # toll-free
        "+1 900 555 0123",  # premium
        "600 555 0123",  # satellite
        "+44 20 7946 0123",
        "+4165550123",  # Romania's code, not a missing 1
        "416 155 0123",
        "416 911 0123",
        "416 555 012",
        "416 555 01234",
        "416 555 0123 ext 4",
        "٤١٦٥٥٥٠١٢٣",
        "",
        None,
        4165550123,
    ],
)
def test_other_numbers(raw):
    assert normalize_canadian_number(raw) is None


# --- Wording ---


def test_text_for_one_section():
    assert build_alert_text([opening()]) == (
        "Universeaty: seats open in COMPSCI 1JC3 LEC C01 (3). "
        "Register: mytimetable.mcmaster.ca Reply STOP to end."
    )


def test_text_for_several_sections():
    assert build_alert_text([opening(), opening(section="LAB L02", seats=1)]) == (
        "Universeaty: seats open in COMPSCI 1JC3 LEC C01 (3), LAB L02 (1). "
        "Register: mytimetable.mcmaster.ca Reply STOP to end."
    )
    openings = [opening(section=f"TUT T{i:02}", seats=i) for i in range(1, 21)]
    text = build_alert_text(openings)
    shown = len(re.findall(r"TUT", text))
    assert 1 < shown < 20
    assert f" and {20 - shown} more. " in text


@pytest.mark.parametrize("count", [1, 2, 3, 50])
@pytest.mark.parametrize(
    ("course", "section"),
    [
        ("COMPSCI 1JC3", "LEC C01"),
        ("X" * 50, "Y" * 100),  # the longest the API accepts
        ("FRANÇAIS 1A03", "LEC – “C01” [é€]"),
    ],
)
def test_text_is_always_one_plain_segment(count, course, section):
    openings = [opening(course, f"{section} {i}", 1000) for i in range(count)]
    text = build_alert_text(openings)
    assert len(text) <= MAX_TEXT_LENGTH
    assert GSM.fullmatch(text)
    assert "(1000)" in text and text.endswith("Reply STOP to end.")


def test_text_names_a_section_once():
    """A number can be on a watch with an email and on one without."""
    assert build_alert_text([opening(), opening()]) == build_alert_text([opening()])


# --- Saving a watch, through the API ---

COURSE, FULL, OPEN = "MATH 1ZA3", ["C01", "C02", "C03"], "C09"


@pytest.fixture
def http(tmp_path, twilio):
    """The API with a real client, for a course with three full sections and an open one."""
    seats = {FALL: {COURSE: {**dict.fromkeys(FULL, 0), OPEN: 5}}}
    client = make_client(tmp_path, seats)
    client.courses = {FALL: [COURSE]}
    client.sms = make_sms(client.db_path, SMS_WATCH_LIMIT="100")
    api.limiter.enabled = False
    with (
        patch.object(api, "client", client),
        patch.object(api, "EMAIL_PASSWORD", "x"),
        patch.object(api, "EMAIL_SENDER", "x@example.com"),
        api.app.test_client() as test_client,
    ):
        yield test_client
    api.limiter.enabled = True


def ask(http, section=FULL[0], **contacts):
    body = {"term_id": FALL, "course_code": COURSE, **contacts}
    return http.post("/watch", json={**body, "section_key": f"{COURSE}-{section}"})


def ask_for_all(http, sections=FULL, **contacts):
    body = {"term_id": FALL, "course_code": COURSE, **contacts}
    keys = [f"{COURSE}-{section}" for section in sections]
    return http.post("/watch/batch", json={**body, "section_keys": keys})


def sign_in(http, email=STUDENT):
    http.set_cookie(
        "session",
        jwt.encode({"sub": email, "exp": 4102444800}, api.JWT_SECRET_KEY, "HS256"),
    )


def saved(client):
    """What is stored for each watch: email or None, number, status."""
    return [
        (
            None if row["email"].startswith("phone:") else row["email"],
            row["phone"],
            row["status"],
        )
        for row in rows(client).values()
    ]


TYPED = "(416) 555-0123"
EMAIL_REQUIRED = "Enter your email. A phone number is optional."
CHOICES = [
    ({"email": "Student@Example.com"}, (STUDENT, None, "pending")),
    ({"email": STUDENT, "phone": ""}, (STUDENT, None, "pending")),
    ({"phone": TYPED, "email": STUDENT}, (STUDENT, PHONE, "pending")),
]


@pytest.mark.parametrize(("contacts", "expected"), CHOICES)
def test_each_choice(http, twilio, contacts, expected):
    response = ask(http, **contacts)
    assert response.status_code == 201
    assert saved(api.client) == [expected]
    for row in rows(api.client).values():
        if expected[1]:
            agreed_at = datetime.fromisoformat(row["phone_agreed_at"])
            assert abs(datetime.now(UTC) - agreed_at) < timedelta(seconds=10)
        else:
            assert row["phone_agreed_at"] is None
    assert ask(http, **contacts).status_code == 409
    assert not twilio.texts


@pytest.mark.parametrize(("contacts", "expected"), CHOICES)
def test_each_choice_for_all_sections(http, contacts, expected):
    response = ask_for_all(http, [*FULL, OPEN], **contacts)
    assert response.status_code == 201
    assert len(response.json["request_ids"]) == 3
    assert saved(api.client) == [expected] * 3
    assert ask_for_all(http, **contacts).json["request_ids"] == []


@pytest.mark.parametrize("send", [ask, ask_for_all])
@pytest.mark.parametrize(
    ("contacts", "words"),
    [
        ({}, EMAIL_REQUIRED),
        ({"email": "", "phone": ""}, EMAIL_REQUIRED),
        # What a page sends that was open during the update
        ({"phone": TYPED}, EMAIL_REQUIRED),
        ({"phone": PHONE, "email": None}, EMAIL_REQUIRED),
        ({"phone": PHONE, "email": ""}, EMAIL_REQUIRED),
        ({"phone": "nope"}, EMAIL_REQUIRED),
        ({"email": "nope"}, "email"),
        ({"email": "nope", "phone": PHONE}, "email"),
        ({"email": 5, "phone": PHONE}, "email"),
        ({"email": "a" * 250 + "@example.com"}, "length"),
        ({"phone": "212 555 0123", "email": STUDENT}, "Canadian mobile number"),
        ({"phone": "nope", "email": STUDENT}, "Canadian mobile number"),
        ({"phone": 4165550123, "email": STUDENT}, "Canadian mobile number"),
        ({"phone": ["416 555 0123"], "email": STUDENT}, "Canadian mobile number"),
    ],
)
def test_contacts_that_are_refused(http, send, contacts, words):
    response = send(http, **contacts)
    assert response.status_code == 400
    assert words in response.json["error"]
    assert not saved(api.client)


def test_other_fields_are_still_required(http):
    response = http.post("/watch", json={"phone": PHONE})
    assert response.status_code == 400
    assert "term_id, course_code, section_key" in response.json["error"]


@pytest.mark.parametrize("send", [ask, ask_for_all])
def test_number_is_added_to_a_watch_without_one(http, send):
    send(http, email=STUDENT)
    before = rows(api.client)
    response = send(http, email=STUDENT, phone=PHONE)
    assert response.status_code == (200 if send is ask else 201)
    after = rows(api.client)
    assert after.keys() == before.keys()
    assert all(row["phone"] == PHONE for row in after.values())
    assert all(row["phone_agreed_at"] for row in after.values())


@pytest.mark.parametrize("send", [ask, ask_for_all])
def test_number_is_never_replaced(http, send):
    send(http, email=STUDENT, phone=PHONE)
    before = rows(api.client)
    answers = [send(http, email=STUDENT, phone=phone) for phone in (PHONE, OTHER_PHONE)]
    assert rows(api.client) == before
    # Nobody can find out which number it is
    assert answers[0].json == answers[1].json
    assert "555" not in answers[1].text and "23" not in answers[1].text
    assert send(http, email=STUDENT).status_code == (409 if send is ask else 201)
    assert rows(api.client) == before


def test_people_do_not_affect_each_others_watches(http):
    ask(http, email=OTHER, phone=PHONE)
    assert ask(http, email=STUDENT, phone=PHONE).status_code == 201
    assert ask(http, email="third@example.com").status_code == 201
    assert saved(api.client) == [
        (OTHER, PHONE, "pending"),
        (STUDENT, PHONE, "pending"),
        ("third@example.com", None, "pending"),
    ]


@pytest.mark.parametrize("status", ["notified", "error", "cancelled"])
@pytest.mark.parametrize("again", [None, OTHER_PHONE])
def test_watching_again_starts_with_what_was_entered_now(http, status, again):
    ask(http, email=STUDENT, phone=PHONE)
    set_rows(api.client, status=status)
    response = ask(http, email=STUDENT, phone=again)
    assert response.status_code == 200 and "reactivated" in response.json["message"]
    assert saved(api.client) == [(STUDENT, again, "pending")]


def set_rows(client, **values):
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        for column, value in values.items():
            conn.execute(f"UPDATE watch_requests SET {column} = ?", (value,))


# --- When texts are unavailable ---


def use_up(client, twilio):
    twilio.set_balance("1.01")
    client.sms.refresh_balance()


def pause(client, twilio):
    client.sms._pause(60)


def turn_off(client, twilio):
    client.sms = SmsAlerts(client.db_path)


UNAVAILABLE = [use_up, pause, turn_off]


def test_available(http):
    response = http.get("/sms")
    assert (response.status_code, response.json) == (
        200,
        {"available": True, "watch_limit": 100},
    )
    assert response.headers["Cache-Control"] == "public, max-age=60"


@pytest.mark.parametrize("stop", UNAVAILABLE)
@pytest.mark.parametrize("send", [ask, ask_for_all])
def test_unavailable(http, twilio, stop, send):
    stop(api.client, twilio)
    assert http.get("/sms").json["available"] is False

    response = send(http, phone=PHONE)
    assert (response.status_code, response.json) == (400, {"error": EMAIL_REQUIRED})
    assert not saved(api.client)

    response = send(http, email=STUDENT, phone=PHONE)
    assert response.status_code == 201
    assert "by email only" in response.json["message"]
    assert saved(api.client)[0] == (STUDENT, None, "pending")


def test_not_set_up(http, twilio):
    turn_off(api.client, twilio)
    twilio.requests.clear()
    api.client.sms.start()
    api.client.sms.alert(PHONE, [opening()])
    api.client.sms.stop()
    assert not twilio.requests


def test_todays_limits_do_not_close_sign_ups(http, twilio):
    """They will most likely be over when a seat opens."""
    with patch.object(
        api.client.sms._storage, "refusal", lambda *args: Refusal.DAILY_LIMIT
    ):
        assert ask(http, email=STUDENT, phone=PHONE).status_code == 201
    assert saved(api.client) == [(STUDENT, PHONE, "pending")]


def test_number_that_had_all_its_texts(http, twilio):
    spend(api.client, PHONE, 15)
    response = ask(http, email=STUDENT, phone=PHONE)
    assert response.status_code == 201
    assert "had all its texts" in response.json["message"]
    assert "email only" in response.json["message"]
    ask(http, email=OTHER, phone=OTHER_PHONE)
    assert saved(api.client) == [
        (STUDENT, None, "pending"),
        (OTHER, OTHER_PHONE, "pending"),
    ]


@pytest.fixture
def two_each(http):
    """The API with the usual limit of two watches per number."""
    api.client.sms = make_sms(api.client.db_path)
    return http


def test_third_watch_with_a_number(two_each):
    for section in ("C01", "C02"):
        assert ask(two_each, section, email=STUDENT, phone=PHONE).status_code == 201

    response = ask(two_each, "C03", email=STUDENT, phone=PHONE)
    assert response.status_code == 201
    assert "by email only" in response.json["message"]
    assert saved(api.client)[-1] == (STUDENT, None, "pending")
    # Still true when the same is entered again, or with another address
    response = ask(two_each, "C03", email=STUDENT, phone=PHONE)
    assert response.status_code == 409
    assert "by email only" in response.json["error"]
    assert "by email only" in ask(two_each, "C03", email=OTHER, phone=PHONE).text
    assert [phone for _, phone, _ in saved(api.client)] == [PHONE, PHONE, None, None]


def test_all_sections_with_a_number(two_each):
    """All of them or none."""
    response = ask_for_all(two_each, phone=PHONE, email=STUDENT)
    assert response.status_code == 400
    assert response.json["error"] == (
        "Texts are limited to 2 active watches. "
        "Leave out the number, or free a place on the Manage page."
    )
    assert str(PhoneWatchLimitError(1)).startswith(
        "Texts are limited to 1 active watch. "
    )
    assert not saved(api.client)

    response = ask_for_all(two_each, FULL[:2], phone=PHONE, email=STUDENT)
    assert response.status_code == 201
    assert ask_for_all(two_each, email=OTHER).status_code == 201
    assert saved(api.client) == [
        *[(STUDENT, PHONE, "pending")] * 2,
        *[(OTHER, None, "pending")] * 3,
    ]


def test_all_sections_with_too_few_places_left(two_each):
    ask(two_each, "C01", email=OTHER, phone=PHONE)
    for sections, status in [
        (["C02", "C03"], 400),
        (["C02", OPEN], 201),  # an open section isn't watched, so it needs no place
        (["C03", OPEN], 400),
    ]:
        before = len(saved(api.client))
        response = ask_for_all(two_each, sections, email=STUDENT, phone=PHONE)
        assert response.status_code == status
        assert len(saved(api.client)) == before + (status == 201)


def test_all_sections_when_some_have_the_number_already(two_each):
    for section in ("C01", "C02"):
        ask(two_each, section, email=STUDENT, phone=PHONE)
    before = rows(api.client)
    response = ask_for_all(two_each, FULL[:2], email=STUDENT, phone=PHONE)
    assert response.status_code == 201 and response.json["request_ids"] == []
    response = ask_for_all(two_each, email=STUDENT, phone=PHONE)
    assert response.status_code == 400
    assert rows(api.client) == before


def test_same_section_counts_once(two_each):
    for email in (STUDENT, OTHER):
        for section in ("C01", "C02"):
            response = ask(two_each, section, email=email, phone=PHONE)
            assert "by email only" not in response.json["message"]
    assert [phone for _, phone, _ in saved(api.client)] == [PHONE] * 4


@pytest.mark.parametrize("status", ["notified", "error", "cancelled"])
def test_ended_watches_make_room(two_each, status):
    def phone_after_asking(section):
        ask(two_each, section, email=STUDENT, phone=PHONE)
        [row] = [
            r for r in rows(api.client).values() if r["section_key"].endswith(section)
        ]
        return row["phone"]

    for section in ("C01", "C02"):
        phone_after_asking(section)
    set_rows(api.client, status=status)
    assert phone_after_asking("C03") == PHONE
    assert phone_after_asking("C01") == PHONE
    assert phone_after_asking("C02") is None


def test_watches_of_finished_terms_make_room(two_each):
    for section in ("C01", "C02"):
        ask(two_each, section, email=STUDENT, phone=PHONE)
    set_rows(api.client, term_id=WINTER)
    ask(two_each, "C03", email=STUDENT, phone=PHONE)
    assert saved(api.client)[-1][1] is None
    ended = [TERMS[0], {"id": WINTER, "name": "Winter 2026"}]
    with patch.object(api.client, "terms", ended):
        ask(two_each, "C03", email=STUDENT, phone=PHONE)
    assert saved(api.client)[-1][1] == PHONE


def test_competing_requests_stay_within_the_limit(two_each):
    def add(section):
        api.client.storage.add_or_update_request(
            STUDENT, FALL, COURSE, section, section, PHONE, phone_limit=2
        )

    threads = [threading.Thread(target=add, args=(f"S{i}",)) for i in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(phone or "" for _, phone, _ in saved(api.client)) == (
        [""] * 10 + [PHONE] * 2
    )


def spend(client, phone, count, age=2 * sms_storage.DAY_SECONDS):
    """Records texts that were sent to a number some time ago."""
    with patch.object(sms_storage.time, "time", lambda: time.time_ns() / 1e9 - age):
        now = Balance(50_000_000, time.time_ns() / 1e9 - age)
        unlimited = make_sms_settings(SMS_DAILY_LIMIT="99", SMS_TOTAL_LIMIT="99")
        for _ in range(count):
            reservation = client.sms._storage.reserve(phone, [], unlimited, now)
            assert isinstance(reservation, int)


def make_sms_settings(**limits):
    return load_sms_settings({**ENV, **limits})[0]


# --- Watches with a number from one IP address ---


@pytest.fixture
def limited(http):
    api.limiter.enabled = True
    api.limiter.reset()
    # Only the limit under test, not the ones on how often to ask
    with patch.object(api.limiter.limiter, "test", wraps=api.limiter.limiter.test):
        yield http
    api.limiter.reset()


def from_ip(http, send, ip, *args, **contacts):
    http.environ_base["REMOTE_ADDR"] = ip
    return send(http, *args, **contacts)


def reset_other_limits():
    """Forgets how often an address asked, but not for how many watches."""
    storage = api.limiter.limiter.storage
    for key in list(storage.storage):
        if "phone-watches" not in key:
            storage.clear(key)


def test_limit_per_ip(limited):
    fifty = [*FULL, *(f"X{i}" for i in range(47))]
    for expected in (201, 201, 429):
        reset_other_limits()
        response = from_ip(
            limited, ask_for_all, "10.0.0.1", fifty, email=STUDENT, phone=PHONE
        )
        assert response.status_code == expected
    assert "Use only an email address" in response.json["error"]

    reset_other_limits()
    both = {"email": OTHER, "phone": OTHER_PHONE}
    assert from_ip(limited, ask, "10.0.0.1", **both).status_code == 429
    assert from_ip(limited, ask, "10.0.0.1", email=OTHER).status_code == 201
    reset_other_limits()
    assert from_ip(limited, ask, "10.0.0.2", **both).status_code == 200


def test_limit_per_ip_cannot_be_avoided(limited):
    """An extra field doesn't make a request count for less."""
    with patch.object(api, "count_phone_watches", wraps=api.count_phone_watches):
        body = {"phone": PHONE, "section_keys": []}
        with api.app.test_request_context("/watch", method="POST", json=body):
            assert api.count_phone_watches() == 1


def test_refused_requests_do_not_count_towards_the_limit(limited):
    for _ in range(3):
        reset_other_limits()
        fifty = [OPEN] * 50
        response = from_ip(
            limited, ask_for_all, "10.0.0.1", fifty, email=STUDENT, phone=PHONE
        )
        assert response.status_code == 400


# --- Manage page ---


def test_manage_page_shows_only_the_last_digits(http):
    ask(http, FULL[0], email=STUDENT, phone=PHONE)
    ask(http, FULL[1], email=STUDENT)
    watch(api.client, None, COURSE, FULL[2], phone=PHONE)
    sign_in(http)
    response = http.get("/user/watches")
    digits = {w["section_display"]: w["phone_digits"] for w in response.json}
    assert digits == {"LEC C01": "23", "LEC C02": None}
    assert "555" not in response.text
    set_rows(api.client, status="notified")
    assert {w["phone_digits"] for w in http.get("/user/watches").json} == {None}


def test_stopping_texts(http):
    ask(http, FULL[0], email=STUDENT, phone=PHONE)
    ask(http, FULL[1], email=STUDENT, phone=OTHER_PHONE)
    ask(http, FULL[0], email=OTHER, phone=PHONE)
    watch(api.client, None, COURSE, FULL[0], phone=PHONE)
    sign_in(http)
    assert http.delete("/user/sms").status_code == 200
    assert saved(api.client) == [
        (STUDENT, None, "pending"),
        (STUDENT, None, "pending"),
        (OTHER, PHONE, "pending"),
        (None, PHONE, "pending_text"),
    ]
    assert OTHER_PHONE not in whole_database(api.client.db_path)
    # With that done, another number can be entered
    assert ask(http, email=STUDENT, phone=OTHER_PHONE).status_code == 200


def test_stopping_texts_needs_a_login(http):
    ask(http, email=STUDENT, phone=PHONE)
    assert http.delete("/user/sms").status_code == 401
    http.set_cookie("session", create_stop_token(STUDENT))
    assert http.delete("/user/sms").status_code == 401
    assert saved(api.client) == [(STUDENT, PHONE, "pending")]


@pytest.mark.parametrize("path", ["/user/sms", "/user/sms/code", "/user/sms/confirm"])
def test_old_endpoints_are_gone(http, path):
    """The earlier frontend hides its text settings when it gets an error here."""
    sign_in(http)
    assert http.get(path).status_code in (404, 405)


@pytest.mark.parametrize("how", ["link", "cancel"])
def test_cancelling_deletes_the_number(http, how):
    ask(http, email=STUDENT, phone=PHONE)
    if how == "link":
        http.post("/alerts/stop", json={"token": create_stop_token(STUDENT)})
    else:
        sign_in(http)
        http.delete("/user/watches/1")
    assert saved(api.client) == [(STUDENT, None, "cancelled")]


# --- Signing in ---


@pytest.mark.parametrize("phone", [TYPED, PHONE, "", None, 5])
@pytest.mark.parametrize("path", ["/auth/request", "/auth/verify"])
def test_signing_in_by_phone_is_refused(http, twilio, path, phone):
    """What a page sends that was open during the update."""
    watch(api.client, None, COURSE, "C01", phone=PHONE)
    before = whole_database(api.client.db_path)
    response = http.post(path, json={"phone": phone, "token": "123456"})
    assert response.status_code == 400
    assert response.json["error"].startswith("You can no longer sign in by phone. Use")
    assert not response.headers.get("Set-Cookie")
    time.sleep(0.05)
    assert not twilio.texts
    assert whole_database(api.client.db_path) == before


PERSON = RequestStorage.phone_person(PHONE)
PATHS = [
    ("GET", "/auth/status"),
    ("GET", "/user/watches"),
    ("DELETE", "/user/watches/1"),
    ("DELETE", "/user/sms"),
]


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": PERSON, "phone": PHONE},  # from signing in by phone
        {"sub": PERSON},
        {"sub": PHONE},
        {"phone": PHONE},
        {"sub": ""},
        {},
    ],
)
def test_sessions_without_an_email(http, claims):
    watch(api.client, None, COURSE, "C01", phone=PHONE)
    token = jwt.encode({**claims, "exp": 4102444800}, api.JWT_SECRET_KEY, "HS256")
    http.set_cookie("session", token)
    before = rows(api.client)
    for method, path in PATHS:
        assert http.open(path, method=method).status_code == 401
    assert rows(api.client) == before
    # Signing in by email replaces it
    api.client.storage.create_auth_token(STUDENT, "ABC-123", 15)
    body = {"email": STUDENT, "token": "abc123"}
    assert http.post("/auth/verify", json=body).status_code == 200
    assert http.get("/auth/status").json == {"email": STUDENT}


def test_sign_in_by_email(http, twilio):
    sent = []
    with patch.object(email_utils, "send_auth_email", lambda *args: sent.append(args)):
        response = http.post("/auth/request", json={"email": f" {STUDENT.upper()} "})
        assert response.json == {"message": "Auth code sent."}
        for _ in range(100):
            if sent:
                break
            time.sleep(0.01)
    [(email, code, _)] = sent
    assert email == STUDENT and re.fullmatch(r"[A-Z0-9]{3}-[A-Z0-9]{3}", code)
    body = {"email": STUDENT, "token": code.replace("-", "").lower()}
    response = http.post("/auth/verify", json=body)
    assert response.status_code == 200
    for part in ("HttpOnly", "Secure", "SameSite=Strict", "Max-Age=86400"):
        assert part in response.headers["Set-Cookie"]
    assert http.get("/auth/status").json == {"email": STUDENT}
    assert http.post("/auth/verify", json=body).status_code == 401
    assert not twilio.texts


def test_sign_in_logs_have_no_numbers(http, caplog):
    caplog.set_level(logging.DEBUG)
    http.post("/auth/request", json={"email": TYPED})
    http.post("/auth/request", json={"phone": TYPED})
    http.post("/auth/verify", json={"phone": TYPED, "token": "123456"})
    assert "4165550123" not in re.sub(r"(?<=\d)[ )-]+(?=\d)", "", caplog.text)


# --- Alerts ---

SECTIONS = [f"C{i:02}" for i in range(1, 41)]


@pytest.fixture
def client(tmp_path, twilio):
    """Every section has an open seat."""
    courses = {"COMPSCI 1JC3": {"C01": 3, "C02": 1}, COURSE: dict.fromkeys(SECTIONS, 2)}
    client = make_client(tmp_path, {FALL: courses})
    client.sms = make_sms(client.db_path)
    return client


@pytest.fixture(autouse=True)
def outbox(monkeypatch):
    box = Outbox()
    monkeypatch.setattr(email_utils, "PersistentSmtpSender", box)
    return box


def send_texts(client):
    while not client.sms._queue.empty():
        client.sms._send_alert(*client.sms._queue.get())


def run_cycle(client):
    client._check_watched_courses()
    run_workers(client)
    send_texts(client)


def alert(client, section, email=STUDENT, phone=PHONE):
    """Watches an open section and runs one cycle. Returns what became of the watch."""
    request_id = watch(client, email, COURSE, section, phone=phone)
    run_cycle(client)
    return statuses(client)[request_id]


def ledger(client):
    with closing(sqlite3.connect(client.db_path)) as conn:
        return [cost for (cost,) in conn.execute("SELECT cost FROM sms_sends")]


def test_email_only(client, twilio, outbox):
    twilio.requests.clear()
    assert alert(client, "C01", phone=None) == "notified"
    assert len(outbox.sent) == 1
    assert not twilio.requests


def test_phone_only(client, twilio, outbox):
    assert alert(client, "C01", email=None) == "notified"
    run_cycle(client)
    assert not outbox.sent
    assert [text["To"] for text in twilio.texts] == [PHONE]
    assert twilio.texts[0]["From"] == ENV["TWILIO_FROM_NUMBER"]
    row = rows(client)[1]
    assert row["notified_at"] and row["notify_fail_count"] == 0
    method, path, headers = twilio.requests[-1]
    assert path == f"/2010-04-01/Accounts/{ENV['TWILIO_ACCOUNT_SID']}/Messages.json"
    assert headers["Authorization"].startswith("Basic ")


def test_both(client, twilio, outbox):
    assert alert(client, "C01") == "notified"
    run_cycle(client)
    assert (len(outbox.sent), len(twilio.texts)) == (1, 1)


def test_one_text_for_everything_in_a_cycle(client, twilio, outbox):
    """Two watches with an email, one of them without texts, and two with only a number."""
    watch(client, STUDENT, "COMPSCI 1JC3", "C01", phone=PHONE)
    watch(client, STUDENT, COURSE, "C08")
    watch(client, None, "COMPSCI 1JC3", "C02", phone=PHONE)
    watch(client, None, "COMPSCI 1JC3", "C01", phone=PHONE)
    watch(client, OTHER, COURSE, "C09")
    run_cycle(client)
    run_cycle(client)
    assert set(statuses(client).values()) == {"notified"}
    assert sorted(mail["email"] for mail in outbox.sent) == [OTHER, STUDENT]
    [text] = twilio.texts
    assert text["To"] == PHONE
    assert "C08" not in text["Body"] and "C09" not in text["Body"]
    for name in ("LEC C01 (3)", "LEC C02 (1)"):
        assert text["Body"].count(name) == 1
    assert len(text["Body"]) <= MAX_TEXT_LENGTH


def test_one_text_when_courses_are_checked_in_groups(client, twilio, outbox):
    watch(client, STUDENT, "COMPSCI 1JC3", "C01", phone=PHONE)
    watch(client, STUDENT, COURSE, "C07")
    watch(client, None, COURSE, "C08", phone=PHONE)
    with patch("timetable_checker.timetable_client.FETCH_DETAILS_GROUP_SIZE", 1):
        run_cycle(client)
    assert (len(outbox.sent), len(twilio.texts)) == (1, 1)
    assert set(statuses(client).values()) == {"notified"}


def test_one_text_for_a_number_with_two_email_addresses(client, twilio, outbox):
    for email in (STUDENT, OTHER):
        watch(client, email, COURSE, "C01", phone=PHONE)
    client._check_watched_courses()
    run_workers(client, count=4)
    send_texts(client)
    assert (len(outbox.sent), len(twilio.texts)) == (2, 1)


def test_text_is_sent_even_if_the_same_persons_email_fails(client, twilio, outbox):
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    watch(client, None, COURSE, "C02", phone=PHONE)
    outbox.result = False
    run_cycle(client)
    assert statuses(client) == {1: "pending", 2: "notified"}
    assert "C02" in twilio.texts[0]["Body"] and "C01" not in twilio.texts[0]["Body"]


@pytest.mark.parametrize("result", [False, "bad recipient", OSError("down")])
def test_no_text_unless_the_email_was_accepted(client, twilio, outbox, result):
    outbox.result = result
    alert(client, "C01")
    assert not twilio.texts


def test_email_failure_then_success_gives_one_text(client, twilio, outbox):
    outbox.result = False
    assert alert(client, "C01") == "pending"
    outbox.result = True
    expire_backoff(client)
    run_cycle(client)
    assert (len(outbox.sent), len(twilio.texts)) == (1, 1)


def test_broken_email_does_not_hold_up_phone_only(client, twilio):
    with patch.object(email_utils, "is_smtp_circuit_open", lambda: True):
        assert alert(client, "C01", email=None) == "notified"
        assert alert(client, "C02") == "pending"


@pytest.mark.parametrize(
    "break_it",
    [
        lambda twilio, sms: twilio.refuse(21610),
        lambda twilio, sms: twilio.refuse(20003, 401),
        lambda twilio, sms: setattr(twilio, "send_reply", (None, None)),
        lambda twilio, sms: setattr(twilio, "send_reply", (500, {})),
        lambda twilio, sms: twilio.set_balance("0"),
        lambda twilio, sms: setattr(sms, "_storage", None),
    ],
)
def test_email_is_the_same_whatever_happens_to_the_text(
    client, twilio, outbox, break_it
):
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    watch(client, None, COURSE, "C02", phone=PHONE)
    break_it(twilio, client.sms)
    for _ in range(2):
        client._check_watched_courses()
        run_workers(client)
        client.sms.start()
        client.sms.stop()
        assert not client.sms._thread.is_alive()
    assert len(outbox.sent) == 1
    assert statuses(client)[1] == "notified"


def test_slow_text_does_not_hold_up_emails(client, twilio, outbox):
    twilio.delay = 1
    watch(client, None, COURSE, "C01", phone=OTHER_PHONE)
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    watch(client, OTHER, COURSE, "C01")
    client.sms.start()
    start = time.monotonic()
    client._check_watched_courses()
    run_workers(client)
    assert time.monotonic() - start < 0.9
    assert len(outbox.sent) == 2
    client.sms.stop()
    assert len(twilio.texts) == 2


# --- Alerts that are only a text and have to wait ---


def daily_limit(client, twilio):
    spend(client, PHONE, 3, age=60)


def daily_limit_for_all(client, twilio):
    for i in range(100):
        spend(client, f"+1416555{i:04}", 1, age=60)


def budget_used(client, twilio):
    client.sms._settings = make_sms_settings(SMS_BUDGET_DOLLARS="0.01")


def no_balance(client, twilio):
    client.sms._balance = None


def old_balance(client, twilio):
    client.sms._balance = Balance(50_000_000, time.time() - 25 * 60 * 60)


@pytest.mark.parametrize(
    "block",
    [
        *UNAVAILABLE,
        daily_limit,
        daily_limit_for_all,
        budget_used,
        no_balance,
        old_balance,
    ],
)
def test_waiting(client, twilio, outbox, caplog, block):
    original = client.sms
    block(client, twilio)
    watch(client, None, COURSE, "C01", phone=PHONE)
    both = watch(client, STUDENT, COURSE, "C02", phone=PHONE)
    run_cycle(client)
    assert statuses(client) == {1: "pending_text", both: "notified"}

    twilio.requests.clear()
    caplog.clear()
    caplog.set_level(logging.INFO)
    for _ in range(20):  # more than NOTIFY_MAX_ATTEMPTS
        run_cycle(client)
    assert not twilio.requests
    assert not [r for r in caplog.records if "text" in r.getMessage().lower()]
    row = rows(client)[1]
    assert row["status"] == "pending_text" and row["phone"] == PHONE
    assert (row["notify_fail_count"], row["last_notify_attempt_at"]) == (0, None)

    # Over at last
    client.sms = original
    client.sms._settings = make_sms_settings()
    client.sms._paused_until = 0
    twilio.set_balance("50")
    client.sms.refresh_balance()
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        conn.execute("UPDATE sms_sends SET sent_at = sent_at - 2 * 86400")
    run_cycle(client)
    assert statuses(client)[1] == "notified"
    assert len(twilio.texts) == 1
    assert "C01" in twilio.texts[0]["Body"] and "C02" not in twilio.texts[0]["Body"]


def test_text_that_waited_too_long(client, twilio):
    watch(client, None, COURSE, "C01", phone=PHONE)
    watch(client, STUDENT, COURSE, "C02", phone=PHONE)
    client._check_watched_courses()
    run_workers(client)
    phone, openings, queued = client.sms._queue.get()
    client.sms._send_alert(phone, openings, queued - 11 * 60)
    assert not twilio.texts
    assert statuses(client) == {1: "pending_text", 2: "notified"}


def test_text_queued_twice_is_sent_once(client, twilio):
    """A text can still be waiting when the next cycle finds the same seat."""
    watch(client, None, COURSE, "C01", phone=PHONE)
    for _ in range(3):
        client._check_watched_courses()
    assert client.sms._queue.qsize() == 3
    send_texts(client)
    assert len(twilio.texts) == 1


def test_texts_stopped_while_one_is_queued(client, twilio):
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    client._check_watched_courses()
    run_workers(client)
    client.storage.remove_phones(STUDENT)
    send_texts(client)
    assert not twilio.texts


# --- Limits ---


def test_sign_in_codes_from_before_count_only_as_spent(client, twilio):
    """They were texted to numbers too, until signing in by phone ended."""
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        conn.executemany(
            "INSERT INTO sms_sends (kind, person, cost, sent_at) VALUES (?, ?, ?, ?)",
            [("code", address_id(PHONE), 20_000, time.time() - 60)] * 100,
        )
    assert client.sms._storage.spent() == 2_000_000
    assert client.sms.refusal(PHONE) is None
    client.sms._settings = make_sms_settings(SMS_BUDGET_DOLLARS="2.01")
    assert client.sms.refusal(PHONE) is Refusal.USED_UP


def test_daily_limit(client, twilio):
    for i, section in enumerate(SECTIONS[:5]):
        alert(client, section, email=STUDENT if i % 2 else None)
    assert len(twilio.texts) == 3
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        conn.execute("UPDATE sms_sends SET sent_at = sent_at - 86401")
    run_cycle(client)  # the phone-only one that was waiting
    assert len(twilio.texts) == 4
    assert set(statuses(client).values()) == {"notified"}


def test_total_limit(client, twilio):
    spend(client, PHONE, 14)
    watch(client, STUDENT, "COMPSCI 1JC3", "C01", phone=PHONE)
    client.fetcher.seats[FALL]["COMPSCI 1JC3"]["C01"] = 0
    assert alert(client, "C01", email=None) == "notified"
    # No text will ever be possible again, so this one can't wait for it
    assert alert(client, "C02", email=None) == "error"
    assert len(twilio.texts) == 1
    assert rows(client)[1]["phone"] is None
    assert statuses(client)[1] == "pending"  # by email


def test_limits_are_for_the_number_whoever_enters_it(client, twilio):
    for i, section in enumerate(SECTIONS[:3]):
        alert(client, section, email=f"s{i}@example.com")
        client.storage.remove_phones(f"s{i}@example.com")
    alert(client, "C04", email=OTHER)
    assert alert(client, "C05", email=None) == "pending_text"
    assert len(twilio.texts) == 3


def test_limit_for_everyone(tmp_path, client, twilio):
    client.sms = make_sms(client.db_path, SMS_DAILY_LIMIT_ALL="2")
    results = [
        alert(client, "C01", email=None, phone=f"+1416555010{i}") for i in range(3)
    ]
    assert results == ["notified", "notified", "pending_text"]
    assert len(twilio.texts) == 2


@pytest.mark.parametrize(
    ("limits", "balance", "same_number", "expected"),
    [
        ({"SMS_BUDGET_DOLLARS": "0.10"}, "50", False, 5),
        ({}, "1.05", False, 2),  # $0.02 each above the floor of $1
        ({"SMS_DAILY_LIMIT_ALL": "4"}, "50", False, 4),
        ({}, "50", True, 3),
        ({"SMS_TOTAL_LIMIT": "1"}, "50", True, 1),
    ],
)
def test_many_threads_compete_for_the_last_texts(
    client, twilio, limits, balance, same_number, expected
):
    """Two instances stand in for two processes."""
    twilio.set_balance(balance)
    instances = [make_sms(client.db_path, **limits) for _ in range(2)]
    twilio.delay = 0.05
    threads = []
    for i, section in enumerate(SECTIONS[:20]):
        phone = PHONE if same_number else f"+14165550{i + 100}"
        request_id = watch(client, None, COURSE, section, phone=phone)
        task = (phone, [opening(COURSE, section, request_id=request_id)], time.time())
        threads.append(threading.Thread(target=instances[i % 2]._send_alert, args=task))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(twilio.texts) == expected
    assert list(statuses(client).values()).count("notified") == expected
    assert sum(ledger(client)) == expected * 20_000
    # Also after a restart
    restarted = make_sms(client.db_path, **limits)
    assert restarted.refusal(PHONE if same_number else "+14165559999")


@pytest.mark.parametrize(
    "reply",
    [
        (401, {"code": 70004}),
        (500, {}),
        (200, {"balance": "13", "currency": "CAD"}),
        (200, {"balance": "lots", "currency": "USD"}),
        (200, {"balance": "NaN", "currency": "USD"}),
        (200, {"currency": "USD"}),
        (200, []),
    ],
)
def test_nothing_is_sent_without_a_balance(client, twilio, reply):
    twilio.balance_reply = reply
    client.sms = make_sms(client.db_path)
    assert client.sms.refusal() is Refusal.PAUSED
    assert alert(client, "C01", email=None) == "pending_text"
    assert not twilio.texts


def test_longer_text_than_expected_is_counted(client, twilio):
    twilio.send_reply = (201, {"num_segments": "3"})
    alert(client, "C01")
    assert ledger(client) == [60_000]


# --- Answers from Twilio ---


def mixed_watches(client):
    """More watches with the same number: one with an email, one without. Both full."""
    client.fetcher.seats[FALL]["COMPSCI 1JC3"] = {"C01": 0, "C02": 0}
    return (
        watch(client, OTHER, "COMPSCI 1JC3", "C01", phone=PHONE),
        watch(client, None, "COMPSCI 1JC3", "C02", phone=PHONE),
    )


@pytest.mark.parametrize("email", [STUDENT, None])
@pytest.mark.parametrize(
    ("code", "ended"),
    [(21610, "cancelled"), (21211, "error"), (21614, "error")],
)
def test_number_that_twilio_refuses(client, twilio, outbox, email, code, ended):
    with_email, without = mixed_watches(client)
    twilio.refuse(code)
    assert alert(client, "C01", email=email) == ("notified" if email else ended)
    assert statuses(client)[with_email] == "pending"
    assert statuses(client)[without] == ended
    assert PHONE not in whole_database(client.db_path)
    assert ledger(client) == []  # Twilio doesn't charge for it

    client.fetcher.seats[FALL]["COMPSCI 1JC3"] = {"C01": 1, "C02": 1}
    run_cycle(client)
    assert statuses(client)[with_email] == "notified"
    assert outbox.sent[-1]["email"] == OTHER
    assert len(twilio.texts) == 1


@pytest.mark.parametrize(
    ("reply", "ended"),
    [
        ({"status": "failed", "error_code": 21610}, "cancelled"),
        ({"status": "undelivered", "error_code": 30006}, "error"),  # landline
    ],
)
def test_refusal_seen_after_sending(client, twilio, outbox, reply, ended):
    with_email, without = mixed_watches(client)
    alert(client, "C01")
    twilio.message_reply = (200, reply)
    assert alert(client, "C02", email=None) == ended
    assert alert(client, "C03", phone=None) == "notified"
    assert len(twilio.texts) == 1
    assert statuses(client)[with_email] == "pending"
    assert statuses(client)[without] == ended
    assert PHONE not in whole_database(client.db_path)


def test_phone_that_cannot_be_reached_twice_in_a_row(client, twilio):
    alert(client, "C01", email=None)
    twilio.message_reply = (200, {"status": "undelivered", "error_code": 30003})
    assert alert(client, "C02", email=None) == "notified"
    assert len(twilio.texts) == 2  # it may just have been switched off
    assert alert(client, "C03", email=None) == "error"
    assert len(twilio.texts) == 2
    # It can be entered again, for instance once it is switched on
    assert alert(client, "C04", email=None) == "notified"


def test_one_delivered_text_clears_an_earlier_failure(client, twilio):
    alert(client, "C01")
    twilio.message_reply = (200, {"status": "undelivered", "error_code": 30003})
    alert(client, "C02")
    assert client.sms._storage.last_text(PHONE)[0] == 1
    twilio.message_reply = (200, {"status": "delivered"})
    alert(client, "C03")
    assert client.sms._storage.last_text(PHONE)[0] == 0


def test_unknown_delivery_changes_nothing(client, twilio):
    for section, reply in [("C01", (200, {"status": "sent"})), ("C02", (500, {}))]:
        twilio.message_reply = reply
        assert alert(client, section, email=None) == "notified"
    assert len(twilio.texts) == 2


def test_other_refusal_is_tried_once_more_later(client, twilio):
    twilio.refuse(99999)
    assert alert(client, "C01", email=None) == "pending_text"
    assert rows(client)[1]["notify_fail_count"] == 1
    run_cycle(client)  # backs off, like a failed email
    assert len(twilio.texts) == 1
    expire_backoff(client)
    run_cycle(client)
    assert len(twilio.texts) == 2
    assert statuses(client) == {1: "error"}
    assert ledger(client) == []


@pytest.mark.parametrize(
    ("code", "status"), [(20003, 401), (21608, 400), (21408, 400), (20429, 429)]
)
def test_account_problem_pauses_texts_for_everyone(client, twilio, code, status):
    watch(client, None, COURSE, "C01", phone=PHONE)
    watch(client, None, COURSE, "C01", phone=OTHER_PHONE)
    twilio.refuse(code, status)
    run_cycle(client)
    run_cycle(client)
    assert len(twilio.texts) == 1
    assert client.sms.refusal() is Refusal.PAUSED
    assert ledger(client) == []
    for row in rows(client).values():
        assert row["status"] == "pending_text" and row["phone"]
        assert row["notify_fail_count"] == 0

    twilio.send_reply = (201, {})
    client.sms._paused_until = 0
    run_cycle(client)
    assert len(twilio.texts) == 3
    assert set(statuses(client).values()) == {"notified"}


def test_suspended_account_is_not_blamed_on_the_number(client, twilio):
    alert(client, "C01")
    twilio.message_reply = (200, {"status": "failed", "error_code": 30002})
    assert alert(client, "C02", email=None) == "pending_text"
    assert client.sms.refusal() is Refusal.PAUSED
    assert client.sms._storage.last_text(PHONE) == (0, None)


@pytest.mark.parametrize("email", [STUDENT, None])
@pytest.mark.parametrize("reply", [(None, None), (302, {}), (500, {}), (503, {})])
def test_lost_answer_is_paid_for_and_not_sent_again(client, twilio, email, reply):
    twilio.send_reply = reply
    assert alert(client, "C01", email=email) == "notified"
    client.sms._paused_until = 0
    run_cycle(client)
    assert len(twilio.texts) == 1
    assert ledger(client) == [20_000]


def test_timeout_is_paid_for_and_not_sent_again(client, twilio):
    twilio.delay = 0.5
    with patch.object(twilio_api, "TIMEOUT_SECONDS", (1, 0.1)):
        assert alert(client, "C01", email=None) == "notified"
    time.sleep(0.6)
    client.sms._paused_until = 0
    run_cycle(client)
    assert len(twilio.texts) == 1
    assert ledger(client) == [20_000]


def test_crash_while_sending_does_not_repeat_the_text(client, twilio):
    watch(client, None, COURSE, "C01", phone=PHONE)
    with (
        patch.object(twilio_api, "send_message", side_effect=SystemExit),
        pytest.raises(SystemExit),
    ):
        run_cycle(client)
    client.sms = make_sms(client.db_path)
    run_cycle(client)
    assert not twilio.texts
    assert ledger(client) == [20_000]


# --- Privacy ---


def test_number_is_deleted_soon_after_the_alert(client, twilio):
    alert(client, "C01")
    alert(client, "C02", email=None)
    watch(client, None, COURSE, "C03", phone=OTHER_PHONE)
    client.sms._storage.clean_up()
    assert rows(client)[1]["phone"] == PHONE
    long_ago = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    set_rows(client, notified_at=long_ago)
    client.sms._storage.clean_up()
    assert [row["phone"] for row in rows(client).values()] == [None, None, OTHER_PHONE]
    assert PHONE[2:] not in whole_database(client.db_path)


def test_logs_have_no_numbers_or_secrets(http, twilio, caplog):
    caplog.set_level(logging.DEBUG)
    client = api.client
    for phone in (PHONE, "416-555-0123", "905 555 0199", "212 555 0144"):
        for contacts in ({"phone": phone}, {"phone": phone, "email": STUDENT}):
            ask(http, **contacts)
            ask_for_all(http, **contacts)
    for section in FULL:
        watch(client, None, COURSE, section, phone=PHONE)
    ask(http, email="416 555 0123")  # in the wrong field
    ask_for_all(http, email="4165550123")
    for section in FULL:
        client.fetcher.seats[FALL][COURSE][section] = 1
        run_cycle(client)
        twilio.refuse(21614 if section == FULL[0] else 99999)
    twilio.send_reply = (None, None)
    client.sms._paused_until = 0
    run_cycle(client)
    assert "***23" in caplog.text
    # Without spaces and dashes; the error message has an example, 905 555 0123
    hidden = ["4165550123", "5550199", "5550144", ENV["TWILIO_API_KEY_SECRET"]]
    lines = re.sub(r"(?<=\d)[ -](?=\d)", "", caplog.text).splitlines()
    assert not [line for line in lines if any(text in line for text in hidden)]


# --- Changing the database ---


def old_database(path, watches=200):
    """A database as the previous version left it, with the tables it used for codes."""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(
            """
            PRAGMA journal_mode = WAL;
            CREATE TABLE watch_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                term_id TEXT NOT NULL,
                course_code TEXT NOT NULL,
                section_key TEXT NOT NULL,
                section_display TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_checked_at TIMESTAMP,
                notified_at TIMESTAMP,
                notify_fail_count INTEGER NOT NULL DEFAULT 0,
                last_notify_attempt_at TIMESTAMP,
                UNIQUE(email, term_id, section_key)
            );
            CREATE INDEX idx_status ON watch_requests(status);
            CREATE INDEX idx_term_course ON watch_requests(term_id, course_code);
            CREATE TABLE sms_phones (
                email TEXT PRIMARY KEY, phone TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL DEFAULT 1, off_reason TEXT,
                agreed_at TEXT NOT NULL, failures INTEGER NOT NULL DEFAULT 0,
                last_sid TEXT
            );
            CREATE TABLE sms_codes (
                email TEXT PRIMARY KEY, phone TEXT NOT NULL, code_hash TEXT NOT NULL,
                agreed_at TEXT NOT NULL, expires_at REAL NOT NULL,
                tries INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE sms_sends (
                id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
                person TEXT NOT NULL, number TEXT, cost INTEGER NOT NULL,
                sent_at REAL NOT NULL
            );
            INSERT INTO sms_sends (kind, person, number, cost, sent_at)
                VALUES ('code', 'hash of an email', NULL, 20000, 1);
            """
        )
        status = ["pending", "notified", "error", "cancelled"]
        conn.executemany(
            "INSERT INTO watch_requests (email, term_id, course_code, section_key, "
            "section_display, status) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    f"s{i // 3}@example.com",
                    FALL,
                    COURSE,
                    f"key{i}",
                    "LEC",
                    status[i % 4],
                )
                for i in range(watches)
            ],
        )
        conn.execute("DELETE FROM watch_requests WHERE id % 10 = 0")  # gaps in the IDs


def watch_rows(path):
    with closing(sqlite3.connect(path)) as conn:
        columns = (
            "id, email, term_id, course_code, section_key, section_display, status, "
            "created_at, last_checked_at, notified_at, notify_fail_count"
        )
        return conn.execute(f"SELECT {columns} FROM watch_requests").fetchall()


def columns(path):
    with closing(sqlite3.connect(path)) as conn:
        return [row[1] for row in conn.execute("PRAGMA table_info(watch_requests)")]


def test_migration_keeps_every_row(tmp_path, twilio):
    path = str(tmp_path / "old.db")
    old_database(path)
    before = watch_rows(path)
    for _ in range(2):  # again after a restart
        storage = RequestStorage(path)
        sms = make_sms(path)
        assert watch_rows(path) == before
        assert columns(path)[-2:] == ["phone", "phone_agreed_at"]
    assert sms._storage.spent() == 20_000
    with closing(sqlite3.connect(path)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert not tables & {"sms_phones", "sms_codes"}

    message, request_id = storage.add_or_update_request(
        "new@example.com", FALL, COURSE, "key1", "LEC", PHONE
    )
    assert request_id > 200  # IDs are never used again
    assert sms._storage.reserve(PHONE, [request_id], sms._settings, sms._balance)


@pytest.mark.parametrize("step", range(4, 14))
def test_interrupted_migration(tmp_path, step):
    """Whichever statement it stops at, nothing is half done and the next start works."""
    path = str(tmp_path / "old.db")
    old_database(path)
    before, columns_before = watch_rows(path), columns(path)

    class Crash(BaseException):
        pass

    class CrashingCursor(sqlite3.Cursor):
        count = 0

        def execute(self, *args):
            self.count += 1
            if self.count == step:
                raise Crash
            return super().execute(*args)

    class CrashingConnection(sqlite3.Connection):
        def cursor(self):
            return super().cursor(CrashingCursor)

    connect = sqlite3.connect
    with (
        patch.object(
            sqlite3,
            "connect",
            lambda *args, **kwargs: connect(
                *args, **kwargs, factory=CrashingConnection
            ),
        ),
        pytest.raises(Crash),
    ):
        RequestStorage(path)
    assert (watch_rows(path), columns(path)) == (before, columns_before)
    RequestStorage(path)
    assert watch_rows(path) == before
    assert "phone" in columns(path)


def test_unusable_database_only_turns_texts_off(tmp_path):
    sms = SmsAlerts(str(tmp_path / "missing" / "sms.db"), make_sms_settings())
    assert sms.refusal() is Refusal.OFF
    sms.alert(PHONE, [opening()])


def test_statistics_count_every_choice(client):
    for email, phone in [(STUDENT, None), (None, PHONE), (OTHER, PHONE)]:
        watch(client, email, COURSE, "C01", phone=phone)
    stats = client.storage.get_course_request_stats(FALL, COURSE)
    assert (stats["total_requests"], stats["active_requests"]) == (3, 3)
    assert client.storage.get_actively_tracked_courses() == [
        {"term_id": FALL, "course_code": COURSE}
    ]
