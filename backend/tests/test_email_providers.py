"""
Tests for the primary SMTP provider and the Gmail backup.

Everything runs against fake servers on localhost. The email modules are loaded
under a private package name, without the real package's __init__ (which starts
the whole app) and without reading a .env file.
"""

import importlib
import logging
import os
import socket
import sqlite3
import ssl
import sys
import threading
import types
from contextlib import closing
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from pathlib import Path

import dotenv
import pytest
import trustme
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult

SOURCE_DIR = Path(__file__).parents[1] / "src" / "timetable_checker"
pytestmark = pytest.mark.filterwarnings("ignore:Requiring AUTH while not requiring TLS")
PACKAGE = "email_modules_under_test"

GMAIL_SENDER = "backup@gmail.example"
GMAIL_PASSWORD = "gmail-secret"
PRIMARY_SENDER = "alerts@primary.example"
PRIMARY_PASSWORD = "primary-secret"
STUDENT = "student@school.example"

# Replies from Gmail's and Resend's documentation, except where noted
RESEND_DAILY_QUOTA = "You have exceeded your daily email sending quota."
RESEND_MONTHLY_QUOTA = "You have exceeded your monthly email sending quota."
GMAIL_LIMIT = (
    "550-5.4.5 Daily user sending limit exceeded. For more information on Gmail\r\n"
    "550 5.4.5 sending limits go to https://support.google.com/a/answer/166852"
)
BAD_RECIPIENT = [
    "550-5.1.1 The email account that you tried to reach does not exist. Please try\r\n"
    "550 5.1.1 double-checking the recipient's email address for typos",
    "550 5.2.1 The email account that you tried to reach is inactive.",
    "553 5.1.2 We weren't able to find the recipient domain.",
    "553 5.1.3 The recipient address <x> is not a valid RFC 5321 address.",
    "550 User unknown",
]
NOT_THE_RECIPIENT = [
    "550 5.2.1 The user you are trying to contact is receiving email at a rate that "
    "prevents additional messages from being delivered.",
    "550 5.7.0 Email relay denied. The sending email account has been temporarily "
    "suspended due to abuse.",
    "550 5.7.1 This message is likely unsolicited email.",
    "552 5.2.2 The email account that you tried to reach is over quota.",
    "553 5.1.7 The sender address <x> is not a valid RFC 5321 address.",
    # As reported by a Resend user
    "550 The primary.example domain is not verified. Please, add and verify your domain",
    "550 You can only send testing emails to your own email address",
    "451 Too many requests. Please limit the number of requests per second.",
]


class FakeServer:
    """An SMTP server that checks the login and records what it accepts."""

    def __init__(self, certificate, username, password, implicit_tls):
        self.messages = []
        self.logins = 0  # login attempts, accepted or not
        self.attempts = 0  # messages offered, accepted or not
        self.reject_login = False
        self.sender_reply = "250 OK"
        self.recipient_reply = "250 OK"
        self.data_reply = "250 OK"
        self.drop_after_data = False
        self._username = username
        self._password = password

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        certificate.configure_cert(context)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self._controller = Controller(
            self,
            hostname="127.0.0.1",
            port=self.port,
            authenticator=self._authenticate,
            auth_required=True,
            **(
                {"ssl_context": context, "auth_require_tls": False}
                if implicit_tls
                else {"tls_context": context, "require_starttls": True}
            ),
        )
        self._controller.start()

    def stop(self):
        if self._controller is not None:
            self._controller.stop()
            self._controller = None

    def _authenticate(self, server, session, envelope, mechanism, auth_data):
        self.logins += 1
        correct = (auth_data.login, auth_data.password) == (
            self._username.encode(),
            self._password.encode(),
        )
        accepted = correct and not self.reject_login
        # handled=False makes aiosmtpd answer a refused login with a 535
        return AuthResult(success=accepted, handled=accepted)

    async def handle_MAIL(self, server, session, envelope, address, options):
        self.attempts += 1
        if self.sender_reply.startswith("250"):
            envelope.mail_from = address
        return self.sender_reply

    async def handle_RCPT(self, server, session, envelope, address, options):
        if self.recipient_reply.startswith("250"):
            envelope.rcpt_tos.append(address)
        return self.recipient_reply

    async def handle_DATA(self, server, session, envelope):
        if self.drop_after_data:
            server.transport.abort()
        elif not self.data_reply.startswith("250"):
            return self.data_reply
        self.messages.append((envelope, message_from_bytes(envelope.content)))
        return self.data_reply

    @property
    def recipients(self):
        return [envelope.rcpt_tos[0] for envelope, _ in self.messages]


@pytest.fixture(scope="session")
def certificate_authority():
    return trustme.CA()


@pytest.fixture
def servers(certificate_authority, monkeypatch, tmp_path):
    ca_file = tmp_path / "ca.pem"
    certificate_authority.cert_pem.write_to_path(ca_file)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    certificate = certificate_authority.issue_cert("localhost")
    started = types.SimpleNamespace(
        primary=FakeServer(certificate, "primary-login", PRIMARY_PASSWORD, False),
        gmail=FakeServer(certificate, GMAIL_SENDER, GMAIL_PASSWORD, True),
        certificate=certificate,
    )
    yield started
    started.primary.stop()
    started.gmail.stop()


@pytest.fixture
def load(servers, monkeypatch, tmp_path):
    """Returns a function that loads email_utils as a fresh start of the backend."""

    def _load(**settings):
        for name in list(sys.modules):
            if name.startswith(PACKAGE):
                del sys.modules[name]
        for name in list(os.environ):
            if name.startswith(("PRIMARY_SMTP_", "EMAIL_", "SMTP_")):
                monkeypatch.delenv(name)
        monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
        monkeypatch.setenv("EMAIL_SENDER", GMAIL_SENDER)
        monkeypatch.setenv("PASSWORD", GMAIL_PASSWORD)
        monkeypatch.setenv("EMAIL_RATE_PER_MINUTE", "100000")
        for name, value in settings.items():
            monkeypatch.setenv(name, str(value))

        package = types.ModuleType(PACKAGE)
        package.__path__ = [str(SOURCE_DIR)]
        monkeypatch.setitem(sys.modules, PACKAGE, package)
        config = importlib.import_module(f"{PACKAGE}.config")
        config.DATABASE_PATH = str(tmp_path / "test.db")
        email_utils = importlib.import_module(f"{PACKAGE}.email_utils")
        gmail = email_utils._providers[-1]
        assert (gmail.host, gmail.port) == ("smtp.gmail.com", 465)
        gmail.host, gmail.port = "localhost", servers.gmail.port
        return email_utils

    yield _load
    for name in list(sys.modules):
        if name.startswith(PACKAGE):
            del sys.modules[name]


@pytest.fixture
def primary_settings(servers):
    return {
        "PRIMARY_SMTP_HOST": "localhost",
        "PRIMARY_SMTP_PORT": servers.primary.port,
        "PRIMARY_SMTP_USERNAME": "primary-login",
        "PRIMARY_SMTP_PASSWORD": PRIMARY_PASSWORD,
        "PRIMARY_SMTP_SENDER": PRIMARY_SENDER,
    }


@pytest.fixture(autouse=True)
def no_credentials_in_logs(caplog):
    caplog.set_level(logging.DEBUG)
    yield
    for secret in (GMAIL_PASSWORD, PRIMARY_PASSWORD, "primary-login"):
        assert secret not in caplog.text


def send_alert(email_utils, recipient=STUDENT, sender=None):
    own_sender = sender or email_utils.PersistentSmtpSender()
    try:
        return own_sender.send(recipient, "Seats open", "<p>Hi</p>", "Hi")
    finally:
        if sender is None:
            own_sender.close()


def end_limit_pause(provider):
    provider.circuit._open_until = provider.circuit._limited_until = 0.0


def send_code(email_utils, recipient=STUDENT):
    return email_utils.send_auth_email(recipient, "ABC-123", "https://x.example/")


# --- Configuration ---


def test_without_settings_everything_goes_through_gmail(
    load, servers, caplog, tmp_path
):
    email_utils = load()
    assert send_alert(email_utils)
    assert send_code(email_utils)
    assert len(servers.gmail.messages) == 2
    for envelope, message in servers.gmail.messages:
        assert envelope.mail_from == GMAIL_SENDER
        assert message["From"] == f"Universeaty Alerts <{GMAIL_SENDER}>"
        assert message["Reply-To"] is None
    assert servers.primary.logins == 0
    assert "primary" not in caplog.text
    assert not (tmp_path / "test.db").exists()


@pytest.mark.parametrize("missing", ["HOST", "USERNAME", "PASSWORD", "SENDER"])
def test_partly_set_warns_and_uses_gmail(
    load, servers, primary_settings, caplog, missing
):
    del primary_settings[f"PRIMARY_SMTP_{missing}"]
    email_utils = load(**primary_settings)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(f"PRIMARY_SMTP_{missing} is missing" in w for w in warnings)
    assert send_alert(email_utils)
    assert len(servers.gmail.messages) == 1
    assert servers.primary.logins == 0


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PRIMARY_SMTP_PORT", "smtp"),
        ("PRIMARY_SMTP_DAILY_LIMIT", "0"),
        ("PRIMARY_SMTP_AUTH_RESERVE", "100"),
        ("PRIMARY_SMTP_SENDER", "Universeaty <alerts@primary.example>"),
    ],
)
def test_invalid_value_warns_and_uses_gmail(
    load, servers, primary_settings, caplog, name, value
):
    email_utils = load(**{**primary_settings, name: value})
    assert f"{name} is not" in caplog.text
    assert send_alert(email_utils)
    assert len(servers.gmail.messages) == 1


def test_defaults(load, primary_settings):
    email_utils = load(**{**primary_settings, "PRIMARY_SMTP_PORT": ""})
    primary = email_utils._providers[0]
    assert (primary.port, primary.implicit_tls) == (587, False)
    assert email_utils.PRIMARY_SMTP_DAILY_LIMIT == 100
    assert email_utils.PRIMARY_SMTP_AUTH_RESERVE == 20


def test_port_465_uses_tls_from_the_start(load, primary_settings):
    primary = load(**{**primary_settings, "PRIMARY_SMTP_PORT": "465"})._providers[0]
    assert primary.implicit_tls


# --- Sending through the primary provider ---


def test_primary_sends_alerts_and_codes(load, servers, primary_settings, caplog):
    email_utils = load(**primary_settings, EMAIL_REPLY_TO="help@primary.example")
    assert send_alert(email_utils)
    assert send_code(email_utils)
    assert servers.gmail.logins == 0
    assert len(servers.primary.messages) == 2
    for envelope, message in servers.primary.messages:
        assert envelope.mail_from == PRIMARY_SENDER
        assert message.get_all("From") == [f"Universeaty Alerts <{PRIMARY_SENDER}>"]
        assert message["Reply-To"] == "help@primary.example"
    assert "via localhost" in caplog.text


@pytest.mark.parametrize("used", ["primary", "gmail"])
def test_extra_headers_reach_either_provider(load, servers, primary_settings, used):
    if used == "gmail":
        servers.primary.stop()
    sender = load(**primary_settings).PersistentSmtpSender()
    header = {"List-Unsubscribe": f"<https://x.example/{'a' * 200}>"}
    assert sender.send(STUDENT, "Seats open", "<p>Hi</p>", "Hi", headers=header)
    sender.close()
    _, message = getattr(servers, used).messages[0]
    assert message["List-Unsubscribe"] == header["List-Unsubscribe"]


def test_primary_with_implicit_tls(load, servers, primary_settings):
    tls_server = FakeServer(
        servers.certificate, "primary-login", PRIMARY_PASSWORD, True
    )
    try:
        email_utils = load(**primary_settings)
        email_utils._providers[0].port = tls_server.port
        email_utils._providers[0].implicit_tls = True
        assert send_alert(email_utils)
        assert len(tls_server.messages) == 1
    finally:
        tls_server.stop()


def test_login_is_never_sent_without_tls(load, servers, primary_settings):
    plain = Controller(object(), hostname="127.0.0.1", port=0)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        plain.port = probe.getsockname()[1]
    plain.start()
    try:
        email_utils = load(**{**primary_settings, "PRIMARY_SMTP_PORT": plain.port})
        assert send_alert(email_utils)
        assert len(servers.gmail.messages) == 1
    finally:
        plain.stop()


def test_connections_are_reused_per_provider(load, servers, primary_settings):
    email_utils = load(
        **primary_settings, PRIMARY_SMTP_DAILY_LIMIT=3, PRIMARY_SMTP_AUTH_RESERVE=0
    )
    sender = email_utils.PersistentSmtpSender()
    for _ in range(6):
        assert send_alert(email_utils, sender=sender)
    sender.close()
    assert (len(servers.primary.messages), servers.primary.logins) == (3, 1)
    assert (len(servers.gmail.messages), servers.gmail.logins) == (3, 1)


# --- Daily limit ---


def test_alerts_stop_at_the_reserve_and_codes_at_the_limit(
    load, servers, primary_settings
):
    email_utils = load(
        **primary_settings, PRIMARY_SMTP_DAILY_LIMIT=5, PRIMARY_SMTP_AUTH_RESERVE=2
    )
    assert all([send_alert(email_utils) for _ in range(4)])
    assert (len(servers.primary.messages), len(servers.gmail.messages)) == (3, 1)
    assert all([send_code(email_utils) for _ in range(3)])
    assert (len(servers.primary.messages), len(servers.gmail.messages)) == (5, 2)
    assert servers.gmail.messages[-1][1]["From"].endswith(f"<{GMAIL_SENDER}>")


def test_count_survives_a_restart_and_resets_at_midnight_utc(
    load, servers, primary_settings, monkeypatch
):
    def load_at(hour, minute):
        email_utils = load(
            **primary_settings,
            PRIMARY_SMTP_DAILY_LIMIT=2,
            PRIMARY_SMTP_AUTH_RESERVE=0,
        )
        now = datetime(2027, 1, 1, hour, minute, tzinfo=UTC) + timedelta(days=day)
        monkeypatch.setattr(
            sys.modules[f"{PACKAGE}.email_quota"],
            "time",
            types.SimpleNamespace(time=now.timestamp),
        )
        return email_utils

    day = 0
    email_utils = load_at(0, 0)
    assert all([send_alert(email_utils) for _ in range(2)])
    assert send_alert(load_at(23, 59))
    assert (len(servers.primary.messages), len(servers.gmail.messages)) == (2, 1)
    day = 1
    assert send_alert(load_at(0, 0))
    assert (len(servers.primary.messages), len(servers.gmail.messages)) == (3, 1)


@pytest.mark.parametrize("stage", ["sender_reply", "recipient_reply", "data_reply"])
@pytest.mark.parametrize(
    "reply",
    [f"450 {RESEND_DAILY_QUOTA}", f"550 {RESEND_MONTHLY_QUOTA}", GMAIL_LIMIT],
)
def test_quota_refusal_pauses_the_primary(
    load, servers, primary_settings, stage, reply
):
    setattr(servers.primary, stage, reply)
    email_utils = load(**primary_settings)
    assert all([send_alert(email_utils) for _ in range(3)])
    assert send_code(email_utils)
    assert servers.primary.attempts == 1
    assert len(servers.gmail.messages) == 4
    assert not email_utils.is_sending_limit_reached()

    setattr(servers.primary, stage, "250 OK")
    end_limit_pause(email_utils._providers[0])
    assert send_alert(email_utils)
    assert len(servers.primary.messages) == 1


def test_unusable_database_falls_back_to_gmail(
    load, servers, primary_settings, tmp_path
):
    (tmp_path / "test.db").mkdir()
    email_utils = load(**primary_settings)
    assert send_alert(email_utils)
    assert len(servers.gmail.messages) == 1


def test_threads_never_exceed_the_limit_or_send_twice(load, servers, primary_settings):
    email_utils = load(
        **primary_settings, PRIMARY_SMTP_DAILY_LIMIT=12, PRIMARY_SMTP_AUTH_RESERVE=2
    )
    recipients = [f"student{i}@school.example" for i in range(32)]
    results = []

    def worker(own_recipients):
        sender = email_utils.PersistentSmtpSender()
        for recipient in own_recipients:
            results.append(send_alert(email_utils, recipient, sender))
        sender.close()

    threads = [
        threading.Thread(target=worker, args=(recipients[i::4],)) for i in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert results == [True] * 32
    assert len(servers.primary.messages) == 10
    delivered = servers.primary.recipients + servers.gmail.recipients
    assert sorted(delivered) == sorted(recipients)


# --- Failover ---


def test_primary_down(load, servers, primary_settings):
    servers.primary.stop()
    email_utils = load(**primary_settings)
    assert send_alert(email_utils)
    assert send_code(email_utils)
    assert len(servers.gmail.messages) == 2
    for envelope, message in servers.gmail.messages:
        assert envelope.mail_from == GMAIL_SENDER
        assert message.get_all("From") == [f"Universeaty Alerts <{GMAIL_SENDER}>"]


@pytest.mark.parametrize(
    "broken",
    [
        {"reject_login": True},
        {"sender_reply": "550 5.1.8 Sender address rejected: domain not verified"},
        {"sender_reply": "421 4.7.0 Try again later"},
        {"recipient_reply": "450 4.2.1 Mailbox busy"},
        {"recipient_reply": "550 Sender address does not exist"},
        *({"recipient_reply": reply} for reply in NOT_THE_RECIPIENT),
        *({"data_reply": reply} for reply in NOT_THE_RECIPIENT),
    ],
    ids=str,
)
def test_refusal_not_about_the_recipient_uses_gmail(
    load, servers, primary_settings, broken
):
    for name, value in broken.items():
        setattr(servers.primary, name, value)
    email_utils = load(
        **primary_settings, PRIMARY_SMTP_DAILY_LIMIT=1, PRIMARY_SMTP_AUTH_RESERVE=0
    )
    assert send_alert(email_utils)
    assert servers.primary.messages == []
    assert len(servers.gmail.messages) == 1
    # The refused email doesn't use up the limit of 1
    for name in broken:
        setattr(servers.primary, name, False if name == "reject_login" else "250 OK")
    assert send_alert(email_utils)
    assert len(servers.primary.messages) == 1


@pytest.mark.parametrize("stage", ["recipient_reply", "data_reply"])
@pytest.mark.parametrize("reply", BAD_RECIPIENT)
def test_bad_recipient_is_not_retried_on_gmail(
    load, servers, primary_settings, stage, reply
):
    setattr(servers.primary, stage, reply)
    email_utils = load(**primary_settings)
    for send in (send_alert, send_code):
        with pytest.raises(email_utils.EmailRecipientInvalidError):
            send(email_utils)
    assert servers.gmail.logins == 0


def test_dropped_connection_after_data_uses_gmail_and_counts(
    load, servers, primary_settings, caplog
):
    servers.primary.drop_after_data = True
    email_utils = load(
        **primary_settings, PRIMARY_SMTP_DAILY_LIMIT=1, PRIMARY_SMTP_AUTH_RESERVE=0
    )
    assert send_alert(email_utils)
    assert len(servers.gmail.messages) == 1
    assert "it may arrive twice" in caplog.text
    # The primary may have accepted it, so it counts towards the limit of 1
    servers.primary.drop_after_data = False
    assert send_alert(email_utils)
    assert servers.primary.attempts == 1


def test_both_providers_down(load, servers, primary_settings):
    servers.primary.stop()
    servers.gmail.stop()
    assert send_alert(load(**primary_settings)) is False


# --- Circuit breaker ---


def test_primary_outage_does_not_pause_gmail(load, servers, primary_settings, caplog):
    servers.primary.reject_login = True
    email_utils = load(**primary_settings, SMTP_CIRCUIT_FAILURE_THRESHOLD=3)
    assert all([send_alert(email_utils) for _ in range(6)])
    # Left alone after 3 emails; smtplib tries two login methods for each
    assert servers.primary.logins == 3 * 2
    assert len(servers.gmail.messages) == 6
    assert "SMTP circuit breaker OPEN for localhost" in caplog.text
    assert not email_utils.is_smtp_circuit_open()


def test_gmail_outage_does_not_pause_the_primary(load, servers, primary_settings):
    email_utils = load(
        **primary_settings,
        PRIMARY_SMTP_DAILY_LIMIT=3,
        PRIMARY_SMTP_AUTH_RESERVE=1,
        SMTP_CIRCUIT_FAILURE_THRESHOLD=1,
    )
    email_utils._providers[-1].circuit.record_failure()
    assert not email_utils.is_smtp_circuit_open()
    assert all([send_alert(email_utils) for _ in range(2)])
    # Nothing is left for alerts now, but access codes still get through
    assert email_utils.is_smtp_circuit_open()
    assert not send_alert(email_utils)
    assert send_code(email_utils)
    assert servers.gmail.logins == 0


def test_gmail_only_circuit_breaker(load, servers):
    servers.gmail.reject_login = True
    email_utils = load(SMTP_CIRCUIT_FAILURE_THRESHOLD=2)
    assert not any([send_alert(email_utils) for _ in range(4)])
    assert servers.gmail.logins == 2 * 2
    assert email_utils.is_smtp_circuit_open()


# --- Gmail's own refusals, with or without a primary provider ---


@pytest.fixture(params=["gmail only", "primary down"])
def load_gmail_last(request, load, servers, primary_settings):
    """Loads email_utils so that every email ends up at Gmail."""
    if request.param == "gmail only":
        return load
    servers.primary.stop()
    return lambda **settings: load(**primary_settings, **settings)


@pytest.mark.parametrize("stage", ["recipient_reply", "data_reply"])
@pytest.mark.parametrize("reply", BAD_RECIPIENT)
def test_gmail_recognises_a_bad_recipient(load_gmail_last, servers, stage, reply):
    setattr(servers.gmail, stage, reply)
    email_utils = load_gmail_last()
    with pytest.raises(email_utils.EmailRecipientInvalidError):
        send_alert(email_utils)
    assert not email_utils.is_sending_limit_reached()


@pytest.mark.parametrize("stage", ["recipient_reply", "data_reply"])
@pytest.mark.parametrize("reply", NOT_THE_RECIPIENT)
def test_gmail_refusal_not_about_the_recipient(load_gmail_last, servers, stage, reply):
    setattr(servers.gmail, stage, reply)
    email_utils = load_gmail_last()
    assert send_alert(email_utils) is False
    # These are about this email, so they do use up one of its attempts
    assert not email_utils.is_sending_limit_reached()


@pytest.mark.parametrize(
    "reply",
    [
        GMAIL_LIMIT,
        "550 5.4.5 Daily user sending quota exceeded.",
        "550 5.4.5 Daily SMTP relay limit exceeded for user.",
        "550 5.7.1 Daily SMTP relay sending limit exceeded for this customer.",
    ],
)
def test_gmail_sending_limit_pauses_gmail(load_gmail_last, servers, reply):
    servers.gmail.data_reply = reply
    email_utils = load_gmail_last(SMTP_CIRCUIT_FAILURE_THRESHOLD=1)
    assert not any([send_alert(email_utils) for _ in range(3)])
    assert servers.gmail.attempts == 1
    assert email_utils.is_smtp_circuit_open()
    assert email_utils.is_sending_limit_reached()

    servers.gmail.data_reply = "250 OK"
    end_limit_pause(email_utils._providers[-1])
    assert send_alert(email_utils)
    assert not email_utils.is_sending_limit_reached()


def test_gmail_limit_does_not_block_a_working_primary(load, servers, primary_settings):
    email_utils = load(**primary_settings)
    email_utils._providers[-1].circuit.record_sending_limit()
    assert not email_utils.is_sending_limit_reached()
    assert send_alert(email_utils)
    assert len(servers.primary.messages) == 1


# --- The notice on the website ---


@pytest.fixture
def set_now(monkeypatch):
    """Returns a function that sets the time of day on 1 January 2027, or days later."""

    def _set(hour, minute=0, day=0):
        now = datetime(2027, 1, 1, hour, minute, tzinfo=UTC) + timedelta(days=day)
        monkeypatch.setattr(
            sys.modules[f"{PACKAGE}.email_quota"],
            "time",
            types.SimpleNamespace(time=now.timestamp),
        )

    return _set


@pytest.fixture
def load_small_primary(load, primary_settings):
    """Loads email_utils with room for one alert and one access code a day."""
    return lambda: load(
        **primary_settings, PRIMARY_SMTP_DAILY_LIMIT=2, PRIMARY_SMTP_AUTH_RESERVE=1
    )


def test_alerts_are_not_paused_while_gmail_works(load_small_primary, set_now):
    email_utils = load_small_primary()
    set_now(12)
    assert not email_utils.are_alerts_paused()
    assert all([send_alert(email_utils) for _ in range(3)])
    assert not email_utils.are_alerts_paused()


def test_alerts_stay_paused_until_gmail_accepts_an_email(
    load_gmail_last, servers, set_now
):
    servers.gmail.data_reply = GMAIL_LIMIT
    settings = {"PRIMARY_SMTP_DAILY_LIMIT": 1, "PRIMARY_SMTP_AUTH_RESERVE": 0}
    email_utils = load_gmail_last(**settings)
    primaries = email_utils._providers[:-1]
    set_now(12)
    for primary in primaries:
        assert primary.quota.reserve()
    assert not send_alert(email_utils)
    assert email_utils.are_alerts_paused()

    # The pause after the refusal ends, which doesn't mean that Gmail works again
    end_limit_pause(email_utils._providers[-1])
    set_now(13)
    assert not email_utils.is_sending_limit_reached()
    assert email_utils.are_alerts_paused()
    assert not send_alert(email_utils)
    assert email_utils.are_alerts_paused()

    email_utils = load_gmail_last(**settings)  # a restart
    set_now(14)
    assert not email_utils.is_sending_limit_reached()
    assert email_utils.are_alerts_paused()

    servers.gmail.data_reply = "250 OK"
    assert send_alert(email_utils)
    assert not email_utils.are_alerts_paused()
    email_utils = load_gmail_last(**settings)
    set_now(14)
    assert not email_utils.are_alerts_paused()


def test_daily_reset_of_the_primary_ends_the_pause(
    load_small_primary, servers, set_now
):
    servers.gmail.data_reply = GMAIL_LIMIT
    email_utils = load_small_primary()
    set_now(20)
    assert send_alert(email_utils)
    assert not send_alert(email_utils)
    assert send_code(email_utils)  # from the reserve, so it says nothing about alerts
    assert email_utils.are_alerts_paused()
    set_now(23, 59)
    assert email_utils.are_alerts_paused()
    set_now(0, day=1)
    assert not email_utils.are_alerts_paused()

    # Used up again, and nothing has shown yet that Gmail still refuses
    assert send_alert(email_utils)
    assert not email_utils.are_alerts_paused()
    end_limit_pause(email_utils._providers[-1])
    assert not send_alert(email_utils)
    assert email_utils.are_alerts_paused()


def test_refusal_just_before_the_reset_still_counts_during_its_pause(
    load_small_primary, servers, set_now
):
    servers.gmail.data_reply = GMAIL_LIMIT
    email_utils = load_small_primary()
    set_now(23, 55)
    assert all([send_alert(email_utils), not send_alert(email_utils)])
    set_now(0, 5, day=1)
    assert not email_utils.are_alerts_paused()
    assert send_alert(email_utils)
    assert email_utils.are_alerts_paused()
    set_now(0, 11, day=1)
    assert not email_utils.are_alerts_paused()


@pytest.mark.parametrize("quota", [RESEND_DAILY_QUOTA, RESEND_MONTHLY_QUOTA])
def test_primary_that_says_its_quota_is_used_up_counts_as_full(
    load, servers, primary_settings, set_now, quota
):
    servers.primary.data_reply = f"550 {quota}"
    servers.gmail.data_reply = GMAIL_LIMIT
    email_utils = load(**primary_settings)
    set_now(12)
    assert not send_alert(email_utils)
    for provider in email_utils._providers:
        end_limit_pause(provider)
    set_now(13)
    assert email_utils.are_alerts_paused()
    servers.primary.data_reply = "250 OK"
    assert send_alert(email_utils)
    assert not email_utils.are_alerts_paused()


def test_old_refusal_by_gmail_alone_runs_out(load, servers, set_now):
    servers.gmail.data_reply = GMAIL_LIMIT
    email_utils = load()
    set_now(12)
    assert not send_alert(email_utils)
    set_now(11, 59, day=1)
    assert email_utils.are_alerts_paused()
    set_now(12, 1, day=1)
    assert not email_utils.are_alerts_paused()


def test_outage_is_not_a_sending_limit(load_gmail_last, servers):
    servers.gmail.reject_login = True
    email_utils = load_gmail_last(SMTP_CIRCUIT_FAILURE_THRESHOLD=1)
    assert not send_alert(email_utils)
    assert email_utils.is_smtp_circuit_open()
    assert not email_utils.are_alerts_paused()


def test_gmail_limit_alone_does_not_pause_alerts(load, servers, primary_settings):
    email_utils = load(**primary_settings)
    email_utils._providers[-1].circuit.record_sending_limit()
    assert not email_utils.are_alerts_paused()


def test_unusable_database_does_not_stop_emails_or_the_status(load, servers, tmp_path):
    (tmp_path / "test.db").mkdir()
    email_utils = load()
    assert send_alert(email_utils)
    email_utils._providers[-1].circuit.record_sending_limit()
    assert email_utils.are_alerts_paused()  # only a restart would forget it


# --- What happens to a watch ---


@pytest.fixture
def watch_client(load, monkeypatch, tmp_path):
    """Returns a function that makes the real client with two watches on an open section."""

    def _make():
        email_utils = load(NOTIFY_BACKOFF_MAX_SECONDS=0)
        module = importlib.import_module(f"{PACKAGE}.timetable_client")
        client_class = module.McMasterTimetableClient
        monkeypatch.setattr(client_class, "_initialize", lambda self: None)
        monkeypatch.setattr(client_class, "start_periodic_tasks", lambda *args: None)
        client = client_class(db_path=str(tmp_path / "watches.db"))
        client.terms = [{"id": "1", "name": "Fall"}]
        section = {
            "section": "C01",
            "key": "key",
            "open_seats": 1,
            "total_seats": 9,
            "block_type": "LEC",
        }
        client.fetcher = types.SimpleNamespace(
            fetch_course_details=lambda *args, **kwargs: {"MATH 1": {"LEC": [section]}}
        )
        for name in ("one", "two"):
            client.storage.add_or_update_request(
                f"{name}@school.example", "1", "MATH 1", "key", "LEC C01"
            )
        return email_utils, client

    return _make


def check_watches(client):
    """Runs one check and sends what it queued. Returns each watch's status."""
    client._check_watched_courses()
    client.notification_queue.put(None)
    client._notification_worker()
    with closing(sqlite3.connect(client.db_path)) as conn:
        return [row[0] for row in conn.execute("SELECT status FROM watch_requests")]


def test_watches_outlast_gmails_sending_limit(watch_client, servers):
    servers.gmail.data_reply = GMAIL_LIMIT
    email_utils, client = watch_client()
    for _ in range(40):  # more than NOTIFY_MAX_ATTEMPTS
        assert check_watches(client) == ["pending", "pending"]
        end_limit_pause(email_utils._providers[-1])
    assert servers.gmail.attempts == 40  # one try per pause, not one per watch

    servers.gmail.data_reply = "250 OK"
    assert check_watches(client) == ["notified", "notified"]
    assert len(servers.gmail.messages) == 2


def test_bad_recipient_still_ends_the_watch(watch_client, servers):
    servers.gmail.recipient_reply = BAD_RECIPIENT[0]
    _, client = watch_client()
    assert check_watches(client) == ["error", "error"]


def test_other_refusals_still_end_the_watch_in_the_end(watch_client, servers):
    servers.gmail.data_reply = "550 5.7.1 This message is likely unsolicited email."
    email_utils, client = watch_client()
    for _ in range(email_utils.SMTP_CIRCUIT_FAILURE_THRESHOLD * 20):
        statuses = check_watches(client)
        email_utils._providers[-1].circuit._open_until = 0.0
    assert statuses == ["error", "error"]
