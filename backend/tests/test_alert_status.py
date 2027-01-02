"""Tests for the endpoint behind the notice that seat alerts are paused."""

import smtplib
from unittest.mock import patch

import pytest

from timetable_checker import api, email_utils

URL = "/alerts/status"


@pytest.fixture
def gmail(tmp_path, monkeypatch):
    """Gmail as the only provider, with its own database. Connecting to it fails."""
    monkeypatch.setattr(email_utils, "DATABASE_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(email_utils, "PRIMARY_SMTP_ENABLED", False)
    [provider] = email_utils._build_providers()
    monkeypatch.setattr(email_utils, "_providers", [provider])
    with (
        patch.object(smtplib, "SMTP_SSL", side_effect=AssertionError),
        patch("requests.Session.request", side_effect=AssertionError),
    ):
        yield provider


@pytest.fixture
def http(gmail):
    api.limiter.reset()
    with api.app.test_client() as test_client:
        yield test_client
    api.limiter.reset()


def test_says_only_whether_alerts_are_paused(http, gmail):
    response = http.get(URL)
    assert (response.status_code, response.json) == (200, {"paused": False})
    gmail.circuit.record_sending_limit()
    response = http.get(URL)
    assert (response.status_code, response.json) == (200, {"paused": True})
    assert response.headers["Cache-Control"] == "public, max-age=60"
    gmail.circuit.record_success()
    assert http.get(URL).json == {"paused": False}


def test_works_without_the_timetable_client(http):
    with patch.object(api, "client", None):
        assert http.get(URL).json == {"paused": False}


def test_only_the_website_can_read_it_and_nobody_can_change_it(http):
    def allowed(origin):
        response = http.get(URL, headers={"Origin": origin})
        return response.headers.get("Access-Control-Allow-Origin")

    assert allowed("https://universeaty.ca") == "https://universeaty.ca"
    assert allowed("https://other.example") is None
    assert http.post(URL, json={"paused": True}).status_code == 405


def test_rate_limit(http):
    codes = [http.get(URL).status_code for _ in range(12)]
    assert codes[0] == 200
    assert 429 in codes
