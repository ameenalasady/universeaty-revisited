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
import ssl
import sys
import threading
import types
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
        ("PRIMARY_SMTP_AUTH_RESERVE", "300"),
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


def test_port_decides_the_tls_mode(load, primary_settings):
    defaults = {**primary_settings, "PRIMARY_SMTP_PORT": ""}
    primary = load(**defaults)._providers[0]
    assert (primary.port, primary.implicit_tls) == (587, False)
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


def test_count_survives_a_restart_and_expires_after_a_day(
    load, servers, primary_settings, monkeypatch
):
    settings = {
        **primary_settings,
        "PRIMARY_SMTP_DAILY_LIMIT": 2,
        "PRIMARY_SMTP_AUTH_RESERVE": 0,
    }
    email_utils = load(**settings)
    assert all([send_alert(email_utils) for _ in range(2)])
    email_utils = load(**settings)
    assert send_alert(email_utils)
    assert (len(servers.primary.messages), len(servers.gmail.messages)) == (2, 1)

    quota_module = sys.modules[f"{PACKAGE}.email_quota"]
    tomorrow = quota_module.time.time() + 24 * 60 * 60 + 1
    monkeypatch.setattr(
        quota_module, "time", types.SimpleNamespace(time=lambda: tomorrow)
    )
    assert send_alert(email_utils)
    assert (len(servers.primary.messages), len(servers.gmail.messages)) == (3, 1)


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
        {"recipient_reply": "550 5.7.1 Relaying denied, account suspended"},
        {"recipient_reply": "550 Sender address does not exist"},
        {"data_reply": "452 4.5.3 Daily quota exceeded"},
        {"data_reply": "550 5.4.5 Daily sending quota exceeded"},
        {"data_reply": "550 Quota exceeded for this address"},
        {"data_reply": "553 Sender address is not verified"},
        {"data_reply": "554 5.7.1 Message rejected as spam"},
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
@pytest.mark.parametrize(
    "reply",
    [
        "550 5.1.1 The email account that you tried to reach does not exist",
        "553 5.1.3 The recipient address is not a valid RFC 5321 address",
        "550 User unknown",
    ],
)
def test_bad_recipient_is_not_retried_on_gmail(
    load, servers, primary_settings, stage, reply
):
    setattr(servers.primary, stage, reply)
    email_utils = load(**primary_settings)
    for send in (send_alert, send_code):
        with pytest.raises(email_utils.EmailRecipientInvalidError):
            send(email_utils)
    assert servers.gmail.logins == 0


def test_gmail_quota_error_does_not_blame_the_recipient(
    load, servers, primary_settings
):
    servers.primary.stop()
    servers.gmail.data_reply = "550 5.4.5 Daily user sending limit exceeded"
    assert send_alert(load(**primary_settings)) is False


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
