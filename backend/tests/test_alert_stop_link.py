import base64
import re
import smtplib
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import jwt
import pytest

from timetable_checker import alert_links, api, email_utils
from timetable_checker.alert_links import (
    StopTokenExpiredError,
    StopTokenInvalidError,
    address_id,
    create_stop_token,
    verify_stop_token,
)
from timetable_checker.exceptions import DatabaseError

from .alert_helpers import FakeSmtpServer, make_client, statuses, watch

EMAIL, OTHER = "student@example.com", "someone.else@example.com"
URL = alert_links.STOP_ENDPOINT_PATH


@pytest.fixture
def client(tmp_path):
    with patch.object(api, "client", make_client(tmp_path, {})):
        yield api.client


@pytest.fixture
def http(client):
    api.limiter.enabled = False
    with api.app.test_client() as test_client:
        yield test_client
    api.limiter.enabled = True


def expired_token():
    with patch.object(alert_links, "STOP_TOKEN_LIFETIME", timedelta(seconds=-1)):
        return create_stop_token(EMAIL)


def login_token():
    return jwt.encode(
        {"sub": EMAIL, "exp": 4102444800}, api.JWT_SECRET_KEY, algorithm="HS256"
    )


def tampered_token():
    header, payload, _ = create_stop_token(EMAIL).split(".")
    _, _, signature = create_stop_token(OTHER).split(".")
    return f"{header}.{payload}.{signature}"


def wrong_purpose_token():
    return jwt.encode(
        {"sub": address_id(EMAIL), "aud": "something-else", "exp": 4102444800},
        alert_links._SIGNING_KEY,
        algorithm="HS256",
    )


# --- Token ---


def test_token_is_tied_to_the_address():
    assert verify_stop_token(create_stop_token(EMAIL)) == address_id(EMAIL)
    assert verify_stop_token(create_stop_token(" Student@Example.com ")) == address_id(
        EMAIL
    )
    assert address_id(EMAIL) != address_id(OTHER)


def test_token_does_not_show_the_address():
    token = create_stop_token(EMAIL)
    readable = token
    for part in token.split(".")[:2]:
        readable += base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)).decode()
    assert "student" not in readable.lower()
    assert "example.com" not in readable.lower()


def test_token_still_works_after_eleven_months():
    with patch.object(alert_links, "datetime") as clock:
        clock.now.side_effect = lambda tz: real_now(tz) - timedelta(days=330)
        token = create_stop_token(EMAIL)
    assert verify_stop_token(token) == address_id(EMAIL)


def real_now(tz):
    from datetime import datetime

    return datetime.now(tz)


def test_expired_token():
    with pytest.raises(StopTokenExpiredError):
        verify_stop_token(expired_token())


@pytest.mark.parametrize(
    "make_token",
    [login_token, tampered_token, wrong_purpose_token, lambda: "abc", lambda: ""],
)
def test_invalid_tokens(make_token):
    with pytest.raises(StopTokenInvalidError) as error:
        verify_stop_token(make_token())
    assert not isinstance(error.value, StopTokenExpiredError)


def test_unsigned_token_is_rejected():
    payload = {"sub": address_id(EMAIL), "aud": alert_links.STOP_AUDIENCE}
    with pytest.raises(StopTokenInvalidError):
        verify_stop_token(
            jwt.encode({**payload, "exp": 4102444800}, None, algorithm="none")
        )


def test_stop_token_is_not_a_login(http):
    http.set_cookie("session", login_token())
    assert http.get("/user/watches").status_code == 200
    http.set_cookie("session", create_stop_token(EMAIL))
    assert http.get("/user/watches").status_code == 401
    assert http.get("/auth/status").status_code == 401


def test_stop_token_signed_with_the_login_key_is_not_a_login(http):
    """The audience claim alone is enough to refuse it."""
    with patch.object(alert_links, "_SIGNING_KEY", api.JWT_SECRET_KEY.encode()):
        http.set_cookie("session", create_stop_token(EMAIL))
    assert http.get("/user/watches").status_code == 401


# --- Endpoint ---


def test_get_changes_nothing(http, client):
    watch(client, EMAIL, "MATH 1ZA3", "C01")
    token = create_stop_token(EMAIL)
    for method in (http.get, http.head):
        response = method(URL, query_string={"token": token})
        assert response.status_code == 302
        target = urlparse(response.location)
        assert parse_qs(target.query) == {"stop": [token]}
        assert response.location.startswith(api.UNIVERSEATY_URL)
    assert set(statuses(client).values()) == {"pending"}


def test_one_click_post(http, client):
    """What a mail provider sends, built from the header of a real alert."""
    watch(client, EMAIL, "MATH 1ZA3", "C01")
    with patch.object(alert_links, "PUBLIC_API_URL", "https://api.example.com"):
        header = alert_links.unsubscribe_headers(create_stop_token(EMAIL))
    url = urlparse(header["List-Unsubscribe"].strip("<>"))
    response = http.post(
        f"{url.path}?{url.query}", data={"List-Unsubscribe": "One-Click"}
    )
    assert response.status_code == 200
    assert set(statuses(client).values()) == {"cancelled"}


def test_only_this_address_and_only_pending_watches(http, client):
    mine = [watch(client, EMAIL, "MATH 1ZA3", s) for s in ("C01", "C02")]
    old_capitals = watch(client, "Student@Example.com", "MATH 1ZA3", "C03")
    notified = watch(client, EMAIL, "MATH 1ZA3", "C04")
    client.storage.update_request_statuses([notified], [], [])
    theirs = watch(client, OTHER, "MATH 1ZA3", "C01")

    response = http.post(URL, json={"token": create_stop_token(EMAIL)})

    assert response.status_code == 200
    assert statuses(client) == {
        mine[0]: "cancelled",
        mine[1]: "cancelled",
        old_capitals: "cancelled",
        notified: "notified",
        theirs: "pending",
    }


def test_response_is_the_same_with_and_without_watches(http, client):
    watch(client, EMAIL, "MATH 1ZA3", "C01")
    token = create_stop_token(EMAIL)
    responses = [
        http.post(URL, json={"token": token}),
        http.post(URL, json={"token": token}),  # already stopped
        http.post(URL, json={"token": create_stop_token("never@example.com")}),
    ]
    assert len({(r.status_code, r.data) for r in responses}) == 1
    assert responses[0].status_code == 200


def test_new_watches_work_after_stopping(http, client):
    request_id = watch(client, EMAIL, "MATH 1ZA3", "C01")
    http.post(URL, json={"token": create_stop_token(EMAIL)})
    watch(client, EMAIL, "MATH 1ZA3", "C01")
    assert statuses(client) == {request_id: "pending"}


@pytest.mark.parametrize(
    ("make_token", "status"),
    [
        (expired_token, 410),
        (login_token, 400),
        (tampered_token, 400),
        (wrong_purpose_token, 400),
        (lambda: "", 400),
        (lambda: 5, 400),
        (lambda: None, 400),
    ],
)
def test_bad_tokens_stop_nothing(http, client, make_token, status):
    watch(client, EMAIL, "MATH 1ZA3", "C01")
    assert http.post(URL, json={"token": make_token()}).status_code == status
    assert set(statuses(client).values()) == {"pending"}


def test_bad_bodies(http):
    assert http.post(URL).status_code == 400
    assert http.post(URL, json=["token"]).status_code == 400
    assert http.post(URL, data="{", content_type="application/json").status_code == 400


def test_database_failure_is_not_reported_as_success(http, client):
    with patch.object(
        client.storage, "stop_pending_watches", side_effect=DatabaseError("locked")
    ):
        response = http.post(URL, json={"token": create_stop_token(EMAIL)})
    assert response.status_code == 500


def test_rate_limit(client):
    api.limiter.reset()
    with api.app.test_client() as test_client:
        codes = [test_client.post(URL, json={}).status_code for _ in range(8)]
    api.limiter.reset()
    assert 429 in codes


# --- Headers in the messages that leave the server ---


@pytest.fixture
def smtp(monkeypatch):
    """
    Delivers every prepared message to a local server. The sender is told there is
    nothing to send, so it never opens a connection of its own.
    """
    server = FakeSmtpServer()
    prepare = email_utils._prepare_message

    def prepare_and_deliver(*args, **kwargs):
        message = prepare(*args, **kwargs)
        with smtplib.SMTP("127.0.0.1", server.server_address[1]) as connection:
            connection.sendmail("alerts@example.com", EMAIL, message.as_string())

    monkeypatch.setattr(email_utils, "EMAIL_SENDER", "alerts@example.com")
    monkeypatch.setattr(email_utils, "EMAIL_PASSWORD", "x")
    monkeypatch.setattr(email_utils, "_prepare_message", prepare_and_deliver)
    yield server
    server.shutdown()
    server.server_close()


OPENING = {
    "course_code": "MATH 1ZA3",
    "term_name": "Fall 2026",
    "term_id": "3202630",
    "section_display": "LEC C01",
    "section_key": "key",
    "open_seats": 2,
    "request_id": 7,
}


def send_alert(public_api_url):
    token = create_stop_token(EMAIL)
    with patch.object(alert_links, "PUBLIC_API_URL", public_api_url):
        headers = alert_links.unsubscribe_headers(token)
    content = email_utils.create_seat_alert(
        [OPENING], alert_links.stop_page_url(token), "now"
    )
    sender = email_utils.PersistentSmtpSender()
    sender.send(EMAIL, *content, headers=headers)
    sender.close()
    return token


def test_alert_has_one_click_headers_and_link(smtp):
    token = send_alert("https://api.example.com/")
    # Checked in the raw text: the email library would wrap the URL into =?utf-8?q?...?=
    assert (
        f"List-Unsubscribe: <https://api.example.com/alerts/stop?token={token}>\r\n"
        in smtp.raw[0]
    )
    assert "List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n" in smtp.raw[0]
    message = smtp.messages[0]
    for kind in ("plain", "html"):
        body = message.get_body((kind,)).get_content()
        assert f"?stop={token}" in body
        assert "Stop all my alerts" in body


@pytest.mark.parametrize("url", ["", "http://api.example.com"])
def test_headers_left_out_without_a_public_https_address(smtp, url):
    send_alert(url)
    assert "List-Unsubscribe" not in smtp.raw[0]


def test_access_code_email_has_no_stop_link_or_headers(smtp):
    email_utils.send_auth_email(EMAIL, "ABC-123", "https://example.com/?token=x")
    message = smtp.messages[0]
    assert "List-Unsubscribe" not in smtp.raw[0]
    for kind in ("plain", "html"):
        body = message.get_body((kind,)).get_content()
        assert not re.search(r"stop", body, re.IGNORECASE)


def test_header_values_cannot_add_more_headers():
    with pytest.raises(ValueError):
        email_utils._UnwrappedHeader("List-Unsubscribe", "<x>\r\nBcc: a@example.com")
