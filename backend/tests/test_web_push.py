"""
Tests for the Web Push protocol: our key, subscriptions, encryption and sending. The push
service is a fake one on localhost, with TLS.
"""

import logging
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import patch

import pytest
import trustme
from cryptography.hazmat.primitives.asymmetric import ec

from timetable_checker import web_push
from timetable_checker.push_alerts import PushAlerts
from timetable_checker.web_push import (
    MAX_PAYLOAD_LENGTH,
    Outcome,
    PushDevice,
    VapidKey,
    encrypt,
    load_vapid_key,
    read_device,
    send,
)

from .push_helpers import (
    APPLE,
    FCM,
    MOZILLA,
    WINDOWS,
    Browser,
    check_authorization,
    decode,
    encode,
    new_vapid_secret,
    point,
    running_push_service,
)


@pytest.fixture(scope="module")
def authority():
    return trustme.CA()


@pytest.fixture
def service(authority, tmp_path, monkeypatch):
    yield from running_push_service(authority, tmp_path, monkeypatch)


@pytest.fixture
def key():
    return VapidKey(new_vapid_secret())


# --- Our key ---


def test_key():
    private = ec.generate_private_key(ec.SECP256R1())
    secret = encode(private.private_numbers().private_value.to_bytes(32, "big"))
    for spelling in (secret, f" {secret}= \n"):
        key, problem = load_vapid_key({"VAPID_PRIVATE_KEY": spelling})
        assert problem is None
        assert key.public == encode(point(private))


@pytest.mark.parametrize("env", [{}, {"VAPID_PRIVATE_KEY": " "}])
def test_no_key_is_not_a_problem(env):
    assert load_vapid_key(env) == (None, None)


@pytest.mark.parametrize(
    "secret",
    [
        "x",
        "your_key_here",
        encode(b"1" * 31),
        encode(b"1" * 33),
        encode(b"\0" * 32),  # not on the curve
        encode(b"\xff" * 32),
        "+" * 43,
        "ä" * 43,
        "-----BEGIN EC PRIVATE KEY-----",
        "A" * 100_000,
    ],
)
def test_bad_key_turns_notifications_off(secret, monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("VAPID_PRIVATE_KEY", secret)
    push = PushAlerts(str(tmp_path / "none.db"))
    push.start()
    push.stop()
    assert push.public_key is None and push.waiting() == {}
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert record.getMessage() == (
        "Browser notifications are off: VAPID_PRIVATE_KEY is not a valid key."
    )


# --- Subscriptions ---


@pytest.mark.parametrize("host", [FCM, MOZILLA, APPLE, "api.push.apple.com", WINDOWS])
def test_push_services(host):
    browser = Browser(host)
    device = read_device(browser.subscription)
    assert device.endpoint == browser.endpoint and device.host == host
    assert browser.path not in f"{device!r} {device}"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/fcm/send/x",
        "HTTPS://fcm.googleapis.com/fcm/send/x",
        "//fcm.googleapis.com/fcm/send/x",
        "ftp://fcm.googleapis.com/x",
        "file:///etc/passwd",
        # Other hosts
        "https://example.com/x",
        "https://googleapis.com/x",
        "https://storage.googleapis.com/x",
        "https://localhost/x",
        "https://127.0.0.1/x",
        "https://[::1]/x",
        "https://2130706433/x",
        "https://169.254.169.254/latest/meta-data",
        "https://192.168.0.1/x",
        # Lookalikes
        "https://fcm.googleapis.com.example.com/x",
        "https://evilfcm.googleapis.com/x",
        "https://evil.fcm.googleapis.com/x",
        "https://fcm-googleapis.com/x",
        "https://fcmxgoogleapis.com/x",
        "https://evilpush.apple.com/x",
        "https://push.apple.com.example.com/x",
        "https://evilnotify.windows.com/x",
        "https://notify.windows.com.example.com/x",
        "https://notify.windows.com/x",
        "https://.notify.windows.com/x",
        "https://fcm.googleapis.com./x",
        "https://fcm.googleapis.cöm/x",
        "https://example.com/fcm.googleapis.com/x",
        "https://example.com?fcm.googleapis.com/x",
        "https://example.com#fcm.googleapis.com/x",
        "https://example.com\\.notify.windows.com/x",
        # User names and ports
        "https://fcm.googleapis.com@example.com/x",
        "https://user@fcm.googleapis.com/x",
        "https://user:password@fcm.googleapis.com/x",
        "https://fcm.googleapis.com:443/x",
        "https://fcm.googleapis.com:22/x",
        "https://fcm.googleapis.com:443@example.com/x",
        # Characters that parsers read differently
        "https://fcm.googleapis.com\\@example.com/x",
        "https://fcm.googleapis.com/x y",
        "https://fcm.googleapis.com/x\r\nHost: example.com",
        "https://fcm.googleapis.com/x\n",
        "\nhttps://fcm.googleapis.com/x",
        "https://fcm.googleapis.com/x\0",
        "https://fcm.googleapis.com/x#y",
        "https://fcm.goog\tleapis.com/x",
        "https://fcm.googleapis.com/é",
        # Incomplete
        "https://fcm.googleapis.com",
        "https://fcm.googleapis.com/",
        "https://fcm.googleapis.com?x",
        "https:///x",
        "",
        "https://fcm.googleapis.com/" + "x" * 1000,
        None,
        5,
        ["https://fcm.googleapis.com/x"],
    ],
)
def test_other_addresses_are_refused(endpoint, service, key):
    subscription = Browser().subscription | {"endpoint": endpoint}
    assert read_device(subscription) is None
    # Nor are they used if one got into the database
    device = PushDevice(endpoint, **subscription["keys"])
    assert send(key, device, b"x").outcome is Outcome.GONE
    assert not service.connections


OFF_CURVE = encode(b"\x04" + b"\x01" * 64)


@pytest.mark.parametrize(
    "subscription",
    [
        None,
        "x",
        5,
        [],
        {},
        {"endpoint": Browser().endpoint},
        {"endpoint": Browser().endpoint, "keys": None},
        {"endpoint": Browser().endpoint, "keys": "p256dh"},
        {"endpoint": Browser().endpoint, "keys": []},
        *(
            {
                **Browser().subscription,
                "keys": {**Browser().subscription["keys"], **bad},
            }
            for bad in (
                {"p256dh": None},
                {"p256dh": ""},
                {"p256dh": 5},
                {"p256dh": OFF_CURVE},
                {"p256dh": encode(b"\x04" + b"\0" * 64)},
                {"p256dh": encode(b"\x02" + b"\x01" * 64)},
                {"p256dh": encode(point(ec.generate_private_key(ec.SECP256R1()))[:64])},
                {"p256dh": "+/" * 44},
                {"p256dh": "A" * 1_000_000},
                {"auth": None},
                {"auth": ""},
                {"auth": encode(b"1" * 15)},
                {"auth": encode(b"1" * 17)},
                {"auth": "ä" * 22},
            )
        ),
    ],
)
def test_bad_subscriptions(subscription):
    assert read_device(subscription) is None


def test_keys_with_padding():
    browser = Browser()
    subscription = browser.subscription
    subscription["keys"] = {k: f"{v}=" for k, v in subscription["keys"].items()}
    assert read_device(subscription) == browser.device


# --- Encryption ---


def test_example_of_rfc_8291():
    """Section 5 of RFC 8291, whose values are in its Appendix A."""

    def private_key(text):
        return ec.derive_private_key(
            int.from_bytes(decode(text), "big"), ec.SECP256R1()
        )

    browser = Browser(
        key=private_key("q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"),
        auth=decode("BTBZMqHH6r4Tts7J_aSIgg"),
    )
    assert browser.subscription["keys"]["p256dh"] == (
        "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcx"
        "aOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
    )
    body = encrypt(
        b"When I grow up, I want to be a watermelon",
        browser.device,
        salt=decode("DGv6ra1nlYgDCS1FRnbzlw"),
        sender=private_key("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"),
    )
    assert encode(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
        "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
        "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
    )
    assert browser.decrypt(body) == b"When I grow up, I want to be a watermelon"


@pytest.mark.parametrize(
    "payload", [b"", "é 1 seat".encode(), b"x" * MAX_PAYLOAD_LENGTH]
)
def test_every_message_has_its_own_keys(payload):
    browser = Browser()
    first, second = (encrypt(payload, browser.device) for _ in range(2))
    assert browser.decrypt(first) == browser.decrypt(second) == payload
    assert first[:16] != second[:16] and first[21:86] != second[21:86]
    assert len(first) <= 4096


def test_message_that_is_too_long():
    with pytest.raises(ValueError):
        encrypt(b"x" * (MAX_PAYLOAD_LENGTH + 1), Browser().device)


# --- Sending ---


@pytest.mark.parametrize("host", [FCM, MOZILLA, APPLE, WINDOWS])
def test_request(service, key, host):
    browser = Browser(host)
    assert send(key, browser.device, b"hello").outcome is Outcome.ACCEPTED
    assert service.connections == [(host, 443)]
    [(path, headers, body)] = service.received
    assert path == browser.path and browser.decrypt(body) == b"hello"
    assert headers["Content-Encoding"] == "aes128gcm"
    assert headers["Urgency"] == "high" and headers["TTL"] == "3600"
    claims = check_authorization(headers["Authorization"], key, host)
    assert claims["sub"] == "https://universeaty.ca"


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (200, Outcome.ACCEPTED),
        (202, Outcome.ACCEPTED),
        (400, Outcome.REFUSED),
        (401, Outcome.REFUSED),
        (403, Outcome.REFUSED),
        (413, Outcome.REFUSED),
        (404, Outcome.GONE),
        (410, Outcome.GONE),
        (429, Outcome.TRY_AGAIN),
        (500, Outcome.TRY_AGAIN),
        (503, Outcome.TRY_AGAIN),
    ],
)
def test_answers(service, key, status, outcome):
    service.answer = status
    result = send(key, Browser().device, b"x")
    assert (result.outcome, result.status) == (outcome, status)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirects_are_not_followed(service, key, status):
    service.answer = status
    service.headers = {"Location": "https://fcm.googleapis.com/elsewhere"}
    assert send(key, Browser().device, b"x").outcome is Outcome.REFUSED
    assert len(service.received) == len(service.connections) == 1


def http_date(seconds):
    return format_datetime(datetime.now(UTC) + timedelta(seconds=seconds), usegmt=True)


@pytest.mark.parametrize(
    ("value", "low", "high"),
    [
        ("120", 120, 120),
        (http_date(300), 200, 300),
        (http_date(-300), 0, 0),
        ("soon", 0, 0),
        ("-5", 0, 0),
        ("", 0, 0),
    ],
)
def test_retry_after(service, key, value, low, high):
    service.answer, service.headers = 429, {"Retry-After": value}
    assert low <= send(key, Browser().device, b"x").retry_after <= high


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        ("hang", Outcome.NO_ANSWER),
        ("drop", Outcome.NO_ANSWER),
        ("closed", Outcome.UNREACHABLE),
    ],
)
def test_no_answer(service, key, answer, outcome, caplog):
    service.answer = answer
    browser = Browser()
    with patch.object(web_push, "TIMEOUT_SECONDS", (0.5, 0.5)):
        assert send(key, browser.device, b"x").outcome is outcome
    assert browser.path not in caplog.text and FCM in caplog.text


def test_wrong_certificate(service, key, monkeypatch, caplog):
    """Someone in between can't read the endpoint."""
    monkeypatch.delenv("REQUESTS_CA_BUNDLE")
    browser = Browser()
    assert send(key, browser.device, b"x").outcome is Outcome.UNREACHABLE
    assert not service.received and browser.path not in caplog.text
