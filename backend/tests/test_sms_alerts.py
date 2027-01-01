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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs

import jwt
import pytest

from timetable_checker import api, email_utils, sms_alerts, sms_storage, twilio_api
from timetable_checker.alert_links import create_stop_token
from timetable_checker.phone_numbers import normalize_canadian_number
from timetable_checker.sms_alerts import MAX_TEXT_LENGTH, SmsAlerts, build_alert_text
from timetable_checker.sms_settings import load_sms_settings
from timetable_checker.sms_storage import Balance

from .alert_helpers import FALL, Outbox, make_client, run_workers, statuses, watch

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

    @property
    def code(self):
        return re.search(r"\b\d{6}\b", self.texts[-1]["Body"])[0]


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
    return SmsAlerts(str(db_path), settings)


@pytest.fixture
def sms(tmp_path, twilio):
    alerts = make_sms(tmp_path / "sms.db")
    alerts.refresh_balance()
    return alerts


def opening(course="COMPSCI 1JC3", section="LEC C01", seats=3):
    return {"course_code": course, "section_display": section, "open_seats": seats}


def add_phone(sms, email=STUDENT, phone=PHONE):
    """A confirmed number, without the text it would take."""
    sms._storage.save_code(email, phone, "123456")
    assert sms._storage.confirm_code(email, "123456")


def send(sms, email=STUDENT, openings=None):
    sms._send_alert(email, openings or [opening()], time.time())


def ledger(sms):
    with sqlite3.connect(sms._storage._db_path) as conn:
        return conn.execute("SELECT kind, cost FROM sms_sends ORDER BY id").fetchall()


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
    ],
)
def test_wrong_settings_turn_texts_off(change):
    settings, problems = load_sms_settings({**ENV, **change})
    assert settings is None
    assert len(problems) == 1 and next(iter(change)) in problems[0]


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
        "Register: mytimetable.mcmaster.ca"
    )


def test_text_for_several_sections():
    assert build_alert_text([opening(), opening(section="LAB L02", seats=1)]) == (
        "Universeaty: seats open in COMPSCI 1JC3 LEC C01 (3), LAB L02 (1). "
        "Register: mytimetable.mcmaster.ca"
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
    assert "(1000)" in text and text.endswith("mytimetable.mcmaster.ca")


def test_code_text_is_one_plain_segment():
    text = sms_alerts.build_code_text("123456")
    assert len(text) <= MAX_TEXT_LENGTH and GSM.fullmatch(text) and "STOP" in text


# --- The person's settings, through the API ---


@pytest.fixture
def http(tmp_path, twilio):
    client = make_client(tmp_path, {})
    client.sms = make_sms(client.db_path)
    client.sms.refresh_balance()
    api.limiter.enabled = False
    with patch.object(api, "client", client), api.app.test_client() as test_client:
        yield test_client
    api.limiter.enabled = True


def sign_in(http, email=STUDENT):
    http.set_cookie(
        "session",
        jwt.encode({"sub": email, "exp": 4102444800}, api.JWT_SECRET_KEY, "HS256"),
    )


def ask_for_code(http, phone="416 555 0123", **body):
    return http.post("/user/sms/code", json={"phone": phone, "agreed": True, **body})


def confirm(http, code):
    return http.post("/user/sms/confirm", json={"code": code})


REQUESTS = [
    ("GET", "/user/sms", None),
    ("POST", "/user/sms/code", {"phone": PHONE, "agreed": True}),
    ("POST", "/user/sms/confirm", {"code": "123456"}),
    ("PUT", "/user/sms", {"enabled": True}),
    ("DELETE", "/user/sms", None),
]


@pytest.mark.parametrize(("method", "path", "body"), REQUESTS)
def test_only_for_signed_in_users(http, twilio, method, path, body):
    assert http.open(path, method=method, json=body).status_code == 401
    http.set_cookie("session", create_stop_token(STUDENT))
    assert http.open(path, method=method, json=body).status_code == 401
    assert not twilio.texts


def test_not_set_up(http, twilio, tmp_path):
    api.client.sms = SmsAlerts(str(tmp_path / "unused.db"))
    twilio.requests.clear()
    sign_in(http)
    for method, path, body in REQUESTS:
        response = http.open(path, method=method, json=body)
        if method == "GET":
            assert (response.status_code, response.json) == (200, {"status": "off"})
        else:
            assert response.status_code == 404
    api.client.sms.start()
    api.client.sms.alert(STUDENT, [opening()])
    api.client.sms.stop()
    assert not twilio.requests
    assert not (tmp_path / "unused.db").exists()


def test_adding_a_number(http, twilio):
    sign_in(http)
    assert http.get("/user/sms").json == {
        "status": "available",
        "phone": None,
        "code_sent_to": None,
        "daily_limit": 3,
        "total_limit": 15,
        "texts_left": 15,
    }

    response = ask_for_code(http)
    assert response.status_code == 200
    assert response.json["code_sent_to"] == "0123"
    assert response.json["phone"] is None
    assert twilio.texts[0]["To"] == PHONE
    assert twilio.texts[0]["From"] == ENV["TWILIO_FROM_NUMBER"]
    method, path, headers = twilio.requests[-1]
    assert path == f"/2010-04-01/Accounts/{ENV['TWILIO_ACCOUNT_SID']}/Messages.json"
    assert headers["Authorization"].startswith("Basic ")

    response = confirm(http, f" {twilio.code[:3]} {twilio.code[3:]} ")
    assert response.status_code == 200
    assert response.json["phone"] == {
        "last_digits": "0123",
        "enabled": True,
        "off_reason": None,
    }
    assert response.json["code_sent_to"] is None
    # When they agreed is recorded, and the code can't be read from the database
    with sqlite3.connect(api.client.db_path) as conn:
        agreed_at = conn.execute("SELECT agreed_at FROM sms_phones").fetchone()[0]
    assert re.match(r"\d{4}-\d\d-\d\dT", agreed_at)


def test_code_is_not_stored_readably(http, twilio):
    sign_in(http)
    ask_for_code(http)
    assert twilio.code not in whole_database(api.client.db_path)


@pytest.mark.parametrize("agreed", [False, None, "true", 1])
def test_has_to_agree(http, twilio, agreed):
    sign_in(http)
    assert ask_for_code(http, agreed=agreed).status_code == 400
    assert not twilio.texts


@pytest.mark.parametrize("phone", ["212 555 0123", "+44 20 7946 0123", "", None, 5])
def test_numbers_outside_canada(http, twilio, phone):
    sign_in(http)
    response = ask_for_code(http, phone=phone)
    assert response.status_code == 400
    assert "Canadian" in response.json["error"]
    assert not twilio.texts


def test_wrong_codes(http, twilio):
    sign_in(http)
    ask_for_code(http)
    right = twilio.code
    wrong = "000000" if right != "000000" else "111111"
    codes = [confirm(http, wrong).status_code for _ in range(5)]
    assert codes == [400, 400, 400, 400, 410]
    assert confirm(http, right).status_code == 410
    assert http.get("/user/sms").json["phone"] is None
    for malformed in ("12345", "abcdef", "", None, 123456):
        assert confirm(http, malformed).status_code == 400


def test_expired_code(http, twilio):
    sign_in(http)
    with patch.object(sms_storage, "CODE_LIFETIME_SECONDS", -1):
        ask_for_code(http)
    assert http.get("/user/sms").json["code_sent_to"] is None
    assert confirm(http, twilio.code).status_code == 410
    api.client.sms._storage.clean_up()
    assert PHONE not in whole_database(api.client.db_path)


def test_a_code_works_once_and_only_for_who_asked(http, twilio):
    sign_in(http)
    ask_for_code(http)
    sign_in(http, OTHER)
    assert confirm(http, twilio.code).status_code == 410
    sign_in(http)
    assert confirm(http, twilio.code).status_code == 200
    assert confirm(http, twilio.code).status_code == 410


def test_code_limit_per_person_and_per_number(http, twilio):
    sign_in(http)
    phones = ["416 555 0123", "416 555 0123", "905 555 0199", "905 555 0188"]
    assert [ask_for_code(http, p).status_code for p in phones] == [200, 200, 200, 429]
    # The refused request leaves the last code working
    assert http.get("/user/sms").json["code_sent_to"] == "0199"
    sign_in(http, OTHER)
    assert ask_for_code(http, "416 555 0123").status_code == 200  # its third
    sign_in(http, "third@example.com")
    assert ask_for_code(http, "416 555 0123").status_code == 429
    assert len(twilio.texts) == 4


def test_removing_does_not_reset_the_limit(http, twilio):
    sign_in(http)
    for _ in range(3):
        ask_for_code(http)
        http.delete("/user/sms")
    assert ask_for_code(http).status_code == 429


def test_code_limit_for_everyone(http, twilio):
    api.client.sms = make_sms(api.client.db_path, SMS_CODE_LIMIT_ALL="2")
    api.client.sms.refresh_balance()
    results = []
    for i in range(3):
        sign_in(http, f"s{i}@example.com")
        results.append(ask_for_code(http, f"416 555 010{i}").status_code)
    assert results == [200, 200, 429]


def test_rate_limits(http):
    api.limiter.enabled = True
    api.limiter.reset()
    sign_in(http)
    with patch.object(api.client.sms, "request_code"):
        codes = [ask_for_code(http).status_code for _ in range(7)]
    with patch.object(api.client.sms, "confirm"):
        tries = [confirm(http, "123456").status_code for _ in range(12)]
    api.limiter.reset()
    assert 429 in codes and 429 in tries


def test_number_moves_to_the_account_that_confirms_it(http, twilio):
    add_phone(api.client.sms, OTHER)
    sign_in(http)
    response = ask_for_code(http)
    assert response.status_code == 200  # doesn't tell that someone else has it
    assert api.client.sms._storage.phone(OTHER)
    confirm(http, twilio.code)
    assert api.client.sms._storage.phone(OTHER) is None
    assert api.client.sms._storage.phone(STUDENT).number == PHONE


def test_changes_only_their_own_number(http):
    add_phone(api.client.sms, OTHER)
    sign_in(http)
    assert http.put("/user/sms", json={"enabled": False}).status_code == 404
    assert http.delete("/user/sms").status_code == 200
    assert api.client.sms._storage.phone(OTHER).enabled


def test_turning_off_and_on(http, twilio):
    add_phone(api.client.sms)
    sign_in(http)
    response = http.put("/user/sms", json={"enabled": False})
    assert response.json["phone"]["enabled"] is False
    assert response.json["phone"]["off_reason"] == "user"
    send(api.client.sms)
    assert not twilio.texts
    assert http.put("/user/sms", json={"enabled": True}).json["phone"]["enabled"]
    send(api.client.sms)
    assert len(twilio.texts) == 1
    assert http.put("/user/sms", json={"enabled": "yes"}).status_code == 400


def test_removing_deletes_the_number(http, twilio):
    sign_in(http)
    ask_for_code(http)
    confirm(http, twilio.code)
    send(api.client.sms)
    ask_for_code(http, "905 555 0199")  # not confirmed
    assert http.delete("/user/sms").json["phone"] is None
    content = whole_database(api.client.db_path)
    for phone in (PHONE, OTHER_PHONE):
        assert phone[2:] not in content
    send(api.client.sms)
    assert len(twilio.texts) == 3


def test_number_hash_is_dropped_after_a_day(sms):
    add_phone(sms)
    send(sms)
    with patch.object(sms_storage.time, "time", lambda: 4102444800):
        sms._storage.clean_up()
    with sqlite3.connect(sms._storage._db_path) as conn:
        assert conn.execute("SELECT number FROM sms_sends").fetchall() == [(None,)]
    assert sms._storage.alerts_sent(STUDENT) == 1


@pytest.mark.parametrize(
    ("code", "http_status", "status", "words"),
    [
        (21614, 400, 400, "can't get our texts"),
        (21211, 400, 400, "can't get our texts"),
        (99999, 400, 400, "can't get our texts"),
        (21610, 400, 409, "START"),
        (21608, 400, 503, "paused"),
        (20003, 401, 503, "paused"),
    ],
)
def test_code_that_twilio_refuses(http, twilio, code, http_status, status, words):
    twilio.refuse(code, http_status)
    sign_in(http)
    response = ask_for_code(http)
    assert response.status_code == status
    assert words in response.json["error"]
    assert PHONE not in response.text
    assert http.get("/user/sms").json["code_sent_to"] is None
    assert sum(cost for _, cost in ledger(api.client.sms)) == 0


def test_code_with_a_lost_answer_still_works(http, twilio):
    twilio.send_reply = (None, None)
    sign_in(http)
    assert ask_for_code(http).status_code == 200
    assert len(twilio.texts) == 1
    assert confirm(http, twilio.code).status_code == 200


def test_used_up_closes_sign_ups_but_not_removal(http, twilio):
    add_phone(api.client.sms)
    twilio.set_balance("1.01")
    api.client.sms.refresh_balance()
    sign_in(http)
    response = http.get("/user/sms")
    assert response.json["status"] == "used_up"
    assert "1.01" not in response.text and "balance" not in response.text
    assert ask_for_code(http, "905 555 0199").status_code == 503
    assert http.delete("/user/sms").json["phone"] is None
    assert not twilio.texts


# --- Limits on alerts ---


def test_daily_limit(sms, twilio):
    add_phone(sms)
    for _ in range(5):
        send(sms)
    assert len(twilio.texts) == 3
    day = sms_storage.DAY_SECONDS
    with sqlite3.connect(sms._storage._db_path) as conn:
        conn.execute("UPDATE sms_sends SET sent_at = sent_at - ?", (day + 1,))
    send(sms)
    assert len(twilio.texts) == 4


def test_daily_limit_also_counts_by_number(sms, twilio):
    add_phone(sms)
    for _ in range(3):
        send(sms)
    add_phone(sms, OTHER)  # the same phone with another address
    send(sms, OTHER)
    assert len(twilio.texts) == 3


def test_total_limit(tmp_path, twilio):
    sms = make_sms(tmp_path / "sms.db", SMS_TOTAL_LIMIT="2", SMS_DAILY_LIMIT="9")
    sms.refresh_balance()
    add_phone(sms)
    for _ in range(4):
        send(sms)
    assert len(twilio.texts) == 2
    assert sms.status(STUDENT)["texts_left"] == 0
    with pytest.raises(sms_alerts.SmsError, match="had all"):
        sms.request_code(STUDENT, OTHER_PHONE)


def test_budget_with_many_threads(tmp_path, twilio):
    """Two instances stand in for two processes."""
    limits = {"SMS_BUDGET_DOLLARS": "0.10", "SMS_COST_DOLLARS": "0.02"}
    instances = [make_sms(tmp_path / "sms.db", **limits) for _ in range(2)]
    twilio.delay = 0.05
    people = [f"s{i}@example.com" for i in range(20)]
    for i, email in enumerate(people):
        add_phone(instances[0], email, f"+14165550{i + 100}")
    for sms in instances:
        sms.refresh_balance()
    threads = [
        threading.Thread(target=send, args=(instances[i % 2], email))
        for i, email in enumerate(people)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(twilio.texts) == 5
    assert instances[0]._storage.spent() == 100_000
    assert instances[0].state() == "used_up"
    # Also after a restart
    restarted = make_sms(tmp_path / "sms.db", **limits)
    restarted.refresh_balance()
    assert restarted.state() == "used_up"


def test_low_balance_with_many_threads(sms, twilio):
    """$1.05 leaves room for two texts of $0.02 above the floor of $1."""
    twilio.set_balance("1.05")
    sms.refresh_balance()
    people = [f"s{i}@example.com" for i in range(8)]
    for i, email in enumerate(people):
        add_phone(sms, email, f"+1416555010{i}")
    threads = [threading.Thread(target=send, args=(sms, e)) for e in people]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(twilio.texts) == 2
    assert sms.state() == "used_up"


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
def test_nothing_is_sent_without_a_balance(tmp_path, twilio, reply):
    sms = make_sms(tmp_path / "sms.db")
    twilio.balance_reply = reply
    assert not sms.refresh_balance()
    add_phone(sms)
    send(sms)
    assert sms.state() == "paused"
    assert not twilio.texts


def test_old_balance_is_not_trusted(sms, twilio):
    add_phone(sms)
    sms._balance = Balance(50_000_000, time.time() - 25 * 60 * 60)
    send(sms)
    assert sms.state() == "paused"
    assert not twilio.texts


def test_longer_text_than_expected_is_counted(sms, twilio):
    twilio.send_reply = (201, {"num_segments": "3"})
    add_phone(sms)
    send(sms)
    assert ledger(sms) == [("alert", 60_000)]


# --- Answers from Twilio ---


def test_stop_reply_turns_texts_off(sms, twilio):
    add_phone(sms)
    twilio.refuse(21610)
    send(sms)
    send(sms)
    assert len(twilio.texts) == 1
    assert sms.status(STUDENT)["phone"]["off_reason"] == "stopped"
    assert ledger(sms) == []  # Twilio doesn't charge for it


def test_stop_reply_seen_after_sending(sms, twilio):
    add_phone(sms)
    send(sms)
    twilio.message_reply = (200, {"status": "failed", "error_code": 21610})
    send(sms)
    assert len(twilio.texts) == 1
    assert sms.status(STUDENT)["phone"]["off_reason"] == "stopped"


@pytest.mark.parametrize("code", [21211, 21614])
def test_bad_number_turns_texts_off(sms, twilio, code):
    add_phone(sms)
    twilio.refuse(code)
    send(sms)
    assert sms.status(STUDENT)["phone"]["off_reason"] == "undeliverable"
    assert ledger(sms) == []


def test_landline_turns_texts_off(sms, twilio):
    add_phone(sms)
    send(sms)
    twilio.message_reply = (200, {"status": "undelivered", "error_code": 30006})
    send(sms)
    assert len(twilio.texts) == 1
    assert sms.status(STUDENT)["phone"]["off_reason"] == "undeliverable"


def test_phone_that_cannot_be_reached_twice_in_a_row(sms, twilio):
    add_phone(sms)
    send(sms)
    twilio.message_reply = (200, {"status": "undelivered", "error_code": 30003})
    send(sms)
    assert len(twilio.texts) == 2  # it may just have been switched off
    send(sms)
    assert len(twilio.texts) == 2
    assert sms.status(STUDENT)["phone"]["off_reason"] == "undeliverable"
    sms.set_enabled(STUDENT, True)
    send(sms)
    assert len(twilio.texts) == 3


def test_one_delivered_text_clears_an_earlier_failure(sms, twilio):
    add_phone(sms)
    send(sms)
    twilio.message_reply = (200, {"status": "undelivered", "error_code": 30003})
    send(sms)
    assert sms._storage.phone(STUDENT).failures == 1
    twilio.message_reply = (200, {"status": "delivered"})
    send(sms)
    assert sms._storage.phone(STUDENT).failures == 0


def test_unknown_delivery_changes_nothing(sms, twilio):
    add_phone(sms)
    for reply in [(200, {"status": "sent"}), (500, {})]:
        twilio.message_reply = reply
        send(sms)
    assert len(twilio.texts) == 2
    assert sms._storage.phone(STUDENT).enabled


@pytest.mark.parametrize(
    ("code", "status"), [(20003, 401), (21608, 400), (21408, 400), (20429, 429)]
)
def test_account_problem_pauses_texts_for_everyone(sms, twilio, code, status):
    add_phone(sms)
    add_phone(sms, OTHER, OTHER_PHONE)
    twilio.refuse(code, status)
    send(sms)
    send(sms, OTHER)
    assert len(twilio.texts) == 1
    assert sms.state() == "paused"
    assert sms._storage.phone(STUDENT).enabled
    assert ledger(sms) == []


def test_suspended_account_is_not_blamed_on_the_number(sms, twilio):
    add_phone(sms)
    send(sms)
    twilio.message_reply = (200, {"status": "failed", "error_code": 30002})
    send(sms)
    assert sms.state() == "paused"
    phone = sms._storage.phone(STUDENT)
    assert phone.enabled and phone.failures == 0


def test_lost_answer_is_paid_for_and_not_sent_again(sms, twilio):
    add_phone(sms)
    twilio.send_reply = (None, None)
    send(sms)
    assert len(twilio.texts) == 1
    assert ledger(sms) == [("alert", 20_000)]
    assert sms._storage.phone(STUDENT).enabled


def test_timeout_is_paid_for_and_not_sent_again(sms, twilio):
    add_phone(sms)
    twilio.delay = 0.5
    with patch.object(twilio_api, "TIMEOUT_SECONDS", (1, 0.1)):
        send(sms)
    time.sleep(0.6)
    assert len(twilio.texts) == 1
    assert ledger(sms) == [("alert", 20_000)]


@pytest.mark.parametrize("status", [302, 500, 503])
def test_server_error_counts_as_maybe_sent(sms, twilio, status):
    add_phone(sms)
    twilio.send_reply = (status, {})
    send(sms)
    assert len(twilio.texts) == 1
    assert ledger(sms) == [("alert", 20_000)]


def test_text_that_waited_too_long_is_dropped(sms, twilio):
    add_phone(sms)
    sms._send_alert(STUDENT, [opening()], time.time() - 11 * 60)
    assert not twilio.texts


def test_logs_have_no_numbers_codes_or_secrets(http, twilio, caplog):
    caplog.set_level(logging.DEBUG)
    sign_in(http)
    ask_for_code(http)
    code = twilio.code
    confirm(http, code)
    send(api.client.sms)
    twilio.refuse(21614)
    send(api.client.sms)
    ask_for_code(http, "905 555 0199")
    ask_for_code(http, "212 555 0144")
    twilio.send_reply = (None, None)
    ask_for_code(http, "905 555 0199")
    assert "***23" in caplog.text
    hidden = ["555", code, ENV["TWILIO_API_KEY_SECRET"]]
    assert not [text for text in hidden if text in caplog.text]


# --- Together with the emails ---


@pytest.fixture
def client(tmp_path, twilio):
    courses = {"COMPSCI 1JC3": {"C01": 3, "C02": 1}, "MATH 1ZA3": {"C01": 2}}
    client = make_client(tmp_path, {FALL: courses})
    client.sms = make_sms(client.db_path)
    client.sms.refresh_balance()
    add_phone(client.sms)
    return client


@pytest.fixture
def outbox(monkeypatch):
    box = Outbox()
    monkeypatch.setattr(email_utils, "PersistentSmtpSender", box)
    return box


def run_cycle(client):
    client._check_watched_courses()
    run_workers(client)


def finish_texts(client):
    client.sms.start()
    client.sms.stop()
    assert not client.sms._thread.is_alive()


def test_one_text_for_a_combined_alert(client, twilio, outbox):
    for course, section in [
        ("COMPSCI 1JC3", "C01"),
        ("COMPSCI 1JC3", "C02"),
        ("MATH 1ZA3", "C01"),
    ]:
        watch(client, STUDENT, course, section)
    watch(client, OTHER, "MATH 1ZA3", "C01")  # has no number
    run_cycle(client)
    run_cycle(client)
    finish_texts(client)
    assert len(outbox.sent) == 2
    assert [text["To"] for text in twilio.texts] == [PHONE]
    body = twilio.texts[0]["Body"]
    assert "COMPSCI 1JC3 LEC C01 (3), LEC C02 (1)" in body and "MATH" in body


@pytest.mark.parametrize("result", [False, "bad recipient", OSError("down")])
def test_no_text_unless_the_email_was_accepted(client, twilio, outbox, result):
    watch(client, STUDENT, "MATH 1ZA3", "C01")
    outbox.result = result
    run_cycle(client)
    finish_texts(client)
    assert not twilio.texts


def test_email_failure_then_success_gives_one_text(client, twilio, outbox):
    watch(client, STUDENT, "MATH 1ZA3", "C01")
    outbox.result = False
    run_cycle(client)
    outbox.result = True
    with sqlite3.connect(client.db_path) as conn:
        conn.execute("UPDATE watch_requests SET last_notify_attempt_at = NULL")
    run_cycle(client)
    finish_texts(client)
    assert (len(outbox.sent), len(twilio.texts)) == (1, 1)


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
    request_id = watch(client, STUDENT, "MATH 1ZA3", "C01")
    break_it(twilio, client.sms)
    run_cycle(client)
    client.sms.start()
    client.sms.stop()
    run_cycle(client)
    assert len(outbox.sent) == 1
    assert statuses(client) == {request_id: "notified"}


def test_slow_text_does_not_hold_up_emails(client, twilio, outbox):
    twilio.delay = 1
    watch(client, STUDENT, "MATH 1ZA3", "C01")
    watch(client, OTHER, "MATH 1ZA3", "C01")
    client.sms.start()
    start = time.monotonic()
    run_cycle(client)
    assert time.monotonic() - start < 0.9
    assert len(outbox.sent) == 2
    client.sms.stop()
    assert len(twilio.texts) == 1


def test_stop_link_also_stops_texts(client, twilio, outbox):
    watch(client, STUDENT, "MATH 1ZA3", "C01")
    with patch.object(api, "client", client), api.app.test_client() as http:
        token = create_stop_token(STUDENT)
        assert http.post("/alerts/stop", json={"token": token}).status_code == 200
    run_cycle(client)
    finish_texts(client)
    assert not outbox.sent and not twilio.texts


def test_unusable_database_only_turns_texts_off(tmp_path, caplog):
    sms = make_sms(tmp_path / "missing" / "sms.db")
    assert sms.state() == "off"
    sms.alert(STUDENT, [opening()])
