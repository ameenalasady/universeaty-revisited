"""Finished terms are left out of the seat check and can't be watched any more."""

import logging
import os
import subprocess
import sys
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from timetable_checker import api, email_utils, terms
from timetable_checker.exceptions import TermFinishedError, TermNotFoundError
from timetable_checker.terms import is_term_finished

from .alert_helpers import (
    FALL,
    WINTER,
    FakeFetcher,
    Outbox,
    make_client,
    rows,
    run_workers,
    statuses,
    watch,
)

EMAIL, MATH, CHEM = "student@example.com", "MATH 1ZA3", "CHEM 1A03"
GONE = "3199999"  # a term MyTimetable doesn't list any more


@pytest.fixture
def set_time(monkeypatch):
    """Sets the time used to tell which terms are finished, in Toronto by default."""

    def _set(time, tzinfo=terms.TORONTO):
        now = datetime.fromisoformat(time).replace(tzinfo=tzinfo)
        monkeypatch.setattr(terms, "_now", lambda: now)

    return _set


# --- The rule ---


@pytest.mark.parametrize(
    "name, last_minute, first_minute",
    [
        ("2026 Fall", "2026-12-31 23:59", "2027-01-01 00:00"),
        ("2027 Winter", "2027-04-30 23:59", "2027-05-01 00:00"),
        ("2026 Spring/Summer", "2026-08-31 23:59", "2026-09-01 00:00"),
        ("2026 Fall/Winter", "2027-04-30 23:59", "2027-05-01 00:00"),
    ],
)
def test_finished_from_midnight_in_toronto(set_time, name, last_minute, first_minute):
    set_time(last_minute)
    assert not is_term_finished(name)
    set_time(first_minute)
    assert is_term_finished(name)


@pytest.mark.parametrize(
    "name, last_minute, first_minute",
    [
        ("2026 Fall", "2027-01-01 04:59", "2027-01-01 05:00"),  # standard time
        ("2027 Winter", "2027-05-01 03:59", "2027-05-01 04:00"),  # daylight saving
        ("2026 Spring/Summer", "2026-09-01 03:59", "2026-09-01 04:00"),
    ],
)
def test_toronto_offset_follows_daylight_saving(
    set_time, name, last_minute, first_minute
):
    set_time(last_minute, UTC)
    assert not is_term_finished(name)
    set_time(first_minute, UTC)
    assert is_term_finished(name)


@pytest.mark.parametrize(
    "day",
    ["2027-03-14 01:59", "2027-03-14 03:00", "2026-11-01 01:30", "2026-11-01 02:00"],
)
def test_clock_changes_do_not_matter(set_time, day):
    set_time(day)
    assert not is_term_finished("2027 Winter")
    assert is_term_finished("2026 Spring/Summer")


@pytest.mark.parametrize(
    "names, last_day, first_day",
    [
        (
            ["Winter 2027", "WINTER 2027", " 2027  winter ", "Winter Term 2027"],
            "2027-04-30",
            "2027-05-01",
        ),
        (
            ["2026 Spring", "Summer 2026", "Spring/Summer 2026", "2026 Spring-Summer"],
            "2026-08-31",
            "2026-09-01",
        ),
        (["Fall 2026", "2026 - Fall", "Fall, 2026"], "2026-12-31", "2027-01-01"),
        (
            [
                "Fall/Winter 2026",
                "2026-2027 Fall/Winter",
                "Fall/Winter 2026-27",
                "Fall 2026/Winter 2027",
            ],
            "2027-04-30",
            "2027-05-01",
        ),
    ],
)
def test_name_variants(set_time, names, last_day, first_day):
    for name in names:
        set_time(f"{last_day} 23:59")
        assert not is_term_finished(name), name
        set_time(f"{first_day} 00:00")
        assert is_term_finished(name), name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "Fall",
        "2026",
        "Fall 26",
        "Fall 20266",
        "Term 3202630",
        "2026 Automne",
        "2026-27 Winter",  # could be either year
        "2026 Fall 2027",
        "Winter/Fall 2026",
        "Fall/Winter 2026-2028",
        "2026 Fall Extended",
        "Winter 2026 Session 2",
    ],
)
def test_unknown_names_are_not_finished_and_logged_once(set_time, caplog, name):
    terms._finished_from.cache_clear()
    set_time("2050-01-01 00:00")
    assert not any([is_term_finished(name) for _ in range(3)])
    [message] = caplog.messages
    assert f"'{name}'" in message


def test_time_zone_data_comes_with_the_requirements():
    """The server may not have the system's time zone files."""
    code = "from zoneinfo import ZoneInfo; ZoneInfo('America/Toronto')"
    env = {**os.environ, "PYTHONTZPATH": ""}
    subprocess.run([sys.executable, "-c", code], env=env, check=True)


# --- The seat check ---


class RecordingFetcher(FakeFetcher):
    def __init__(self, seats):
        super().__init__(seats)
        self.calls = []

    def fetch_course_details(self, term_id, course_codes, timeout=None):
        self.calls.append((term_id, sorted(course_codes)))
        return super().fetch_course_details(term_id, course_codes)


@pytest.fixture
def outbox(monkeypatch):
    box = Outbox()
    monkeypatch.setattr(email_utils, "PersistentSmtpSender", box)
    monkeypatch.setattr(email_utils, "is_smtp_circuit_open", lambda: False)
    return box


@pytest.fixture
def client(tmp_path, outbox):
    """A client where both courses are open in both terms."""
    seats = {term: {MATH: {"C01": 1}, CHEM: {"C01": 1}} for term in (FALL, WINTER)}
    client = make_client(tmp_path, seats)
    client.fetcher = RecordingFetcher(seats)
    client.courses = {term: [MATH, CHEM] for term in (FALL, WINTER)}
    client.storage.record_seat_snapshots_batch = Mock()
    return client


def check(client):
    client._check_watched_courses()
    run_workers(client)


def skip_messages(caplog):
    return [m for m in caplog.messages if "term is finished" in m]


def test_finished_term_is_left_out(client, outbox, set_time, caplog):
    fall = [watch(client, EMAIL, course, "C01", FALL) for course in (MATH, CHEM)]
    winter = watch(client, EMAIL, MATH, "C01", WINTER)
    gone = watch(client, EMAIL, MATH, "C01", GONE)
    before = rows(client)

    set_time("2027-01-01 00:00")
    with caplog.at_level(logging.INFO):
        check(client)

    assert client.fetcher.calls == [(WINTER, [MATH])]
    [snapshots] = client.storage.record_seat_snapshots_batch.call_args.args
    assert {s["term_id"] for s in snapshots} == {WINTER}
    [email] = outbox.sent
    assert "Fall 2026" not in email["text"]
    after = rows(client)
    assert [after[i] for i in fall] == [before[i] for i in fall]
    assert after[winter]["status"] == "notified"
    assert after[gone]["status"] == "error"
    [message] = skip_messages(caplog)
    assert "Skipped 2 watches" in message


def test_tracked_course_of_a_finished_term_is_left_out(client, set_time, caplog):
    """Recently notified or cancelled watches keep a course in the check for its charts."""
    cancelled = watch(client, EMAIL, MATH, "C01", FALL)
    client.storage.cancel_request(EMAIL, cancelled)
    check(client)
    assert client.fetcher.calls == [(FALL, [MATH])]

    client.fetcher.calls.clear()
    set_time("2027-01-01 00:00")
    with caplog.at_level(logging.INFO):
        check(client)
    assert client.fetcher.calls == []
    assert skip_messages(caplog) == []  # no watch was skipped


def test_last_check_before_the_term_ends(client, outbox, set_time):
    request_id = watch(client, EMAIL, MATH, "C01", FALL)
    set_time("2026-12-31 23:59")
    check(client)
    assert statuses(client) == {request_id: "notified"}
    assert len(outbox.sent) == 1


def test_only_finished_terms_left(client, outbox, set_time, caplog):
    client.fetcher.refresh_session = Mock()
    for course in (MATH, CHEM):
        watch(client, EMAIL, course, "C01", FALL)
    before = rows(client)
    set_time("2027-01-01 00:00")
    with caplog.at_level(logging.INFO):
        for _ in range(4):
            check(client)
            assert client.consecutive_empty_cycles == 0

    assert client.fetcher.calls == []
    client.fetcher.refresh_session.assert_not_called()
    client.storage.record_seat_snapshots_batch.assert_not_called()
    assert outbox.sent == []
    assert rows(client) == before
    assert len(skip_messages(caplog)) == 4


def test_term_with_an_unknown_name_is_still_checked(client, set_time):
    request_id = watch(client, EMAIL, MATH, "C01", FALL)
    client.terms = [{"id": FALL, "name": "Automne 2026"}]
    set_time("2030-01-01 00:00")
    check(client)
    assert statuses(client) == {request_id: "notified"}


# --- New watches ---


def test_client_refuses_watches_for_finished_terms(client, set_time):
    set_time("2027-01-01 00:00")
    single = (client.add_course_watch_request, f"{MATH}-C01")
    batch = (client.add_batch_course_watch_request, [f"{MATH}-C01"])
    for add, sections in (single, batch):
        with pytest.raises(TermFinishedError):
            add(EMAIL, FALL, MATH, sections)
        with pytest.raises(TermNotFoundError):
            add(EMAIL, GONE, MATH, sections)
    assert client.fetcher.calls == []
    assert rows(client) == {}


@pytest.fixture
def http(client, monkeypatch):
    client.fetcher.seats = {t: {MATH: {"C01": 0}} for t in (FALL, WINTER)}
    monkeypatch.setattr(api, "client", client)
    monkeypatch.setattr(api, "EMAIL_SENDER", "alerts@example.com")
    monkeypatch.setattr(api, "EMAIL_PASSWORD", "password")
    monkeypatch.setattr(api.limiter, "enabled", False)
    return api.app.test_client()


@pytest.mark.parametrize(
    "path, sections",
    [
        ("/watch", {"section_key": f"{MATH}-C01"}),
        ("/watch/batch", {"section_keys": [f"{MATH}-C01"]}),
    ],
)
def test_api_refuses_watches_for_finished_terms(client, http, set_time, path, sections):
    def post(term_id):
        body = {"email": EMAIL, "term_id": term_id, "course_code": MATH, **sections}
        return http.post(path, json=body)

    # A cancelled watch can't be started again either
    cancelled = watch(client, EMAIL, MATH, "C01", FALL)
    client.storage.cancel_request(EMAIL, cancelled)
    set_time("2027-01-01 00:00")
    response = post(FALL)
    assert response.status_code == 400
    assert response.json == {
        "error": "The Fall 2026 term is over, so its courses can no longer be watched."
    }
    assert statuses(client) == {cancelled: "cancelled"}
    assert post(WINTER).status_code == 201


def test_terms_response_says_which_are_finished(client, http, set_time):
    def finished():
        response = http.get("/terms").json
        assert [{"id": t["id"], "name": t["name"]} for t in response] == client.terms
        return [t["finished"] for t in response]

    set_time("2026-12-31 23:59")
    assert finished() == [False, False]
    set_time("2027-01-01 00:00")
    assert finished() == [True, False]


def test_courses_of_a_finished_term_can_still_be_viewed(http, set_time):
    set_time("2027-01-01 00:00")
    assert http.get(f"/terms/{FALL}/courses").json == [MATH, CHEM]
