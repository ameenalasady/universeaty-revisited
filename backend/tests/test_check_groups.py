"""The seat check fetches courses in groups, so one slow request can't lose a whole term."""

import logging
import sqlite3

import pytest
import requests

from timetable_checker import alert_links, email_utils, timetable_client
from timetable_checker.timetable_fetcher import TimetableFetcher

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

EMAIL, OTHER = "student@example.com", "someone.else@example.com"


class GroupFetcher(FakeFetcher):
    """Records every request and fails those that contain one of the `failing` courses."""

    def __init__(self, seats):
        super().__init__(seats)
        self.calls = []
        self.timeouts = set()
        self.failing = set()
        self.raises = False
        self.refreshes = 0

    def fetch_course_details(self, term_id, course_codes, timeout=None):
        self.calls.append((term_id, list(course_codes)))
        self.timeouts.add(timeout)
        if self.failing & set(course_codes):
            self.on_fetch(term_id)
            if self.raises:
                raise TimeoutError
            # What the real fetcher returns after a timeout or an API error
            return {code: {} for code in course_codes}
        details = super().fetch_course_details(term_id, course_codes)
        known = self.seats.get(term_id, {})
        return {code: details[code] if code in known else {} for code in course_codes}

    def refresh_session(self):
        self.refreshes += 1

    @property
    def groups(self):
        return [codes for _, codes in self.calls]


def course(n):
    return f"MATH {n:03}"


@pytest.fixture
def outbox(monkeypatch):
    box = Outbox()
    monkeypatch.setattr(email_utils, "PersistentSmtpSender", box)
    monkeypatch.setattr(email_utils, "is_smtp_circuit_open", lambda: False)
    monkeypatch.setattr(alert_links, "PUBLIC_API_URL", "https://api.example.com")
    return box


@pytest.fixture
def setup(tmp_path, monkeypatch, outbox):
    """Makes a client that checks two courses per group, in order: 0 and 1, 2 and 3..."""
    monkeypatch.setattr(timetable_client, "FETCH_DETAILS_GROUP_SIZE", 2)
    monkeypatch.setattr(timetable_client.random, "shuffle", list.sort)

    def make(fall=0, winter=0, seats=1):
        """Each term offers this many courses, which all have open seats by default."""
        data = {
            term: {course(n): {"C01": seats} for n in range(count)}
            for term, count in ((FALL, fall), (WINTER, winter))
        }
        client = make_client(tmp_path, data)
        client.fetcher = GroupFetcher(data)
        return client

    return make


def cycle(client):
    client.fetcher.calls.clear()
    client._check_watched_courses()
    run_workers(client)


def snapshot_courses(client):
    with sqlite3.connect(client.db_path) as conn:
        return sorted(
            code for (code,) in conn.execute("SELECT course_code FROM seat_snapshots")
        )


def test_default_size_covers_every_course_once(tmp_path, outbox):
    counts = {FALL: 204, WINTER: 112}
    data = {t: {course(n): {"C01": 0} for n in range(c)} for t, c in counts.items()}
    client = make_client(tmp_path, data)
    client.fetcher = GroupFetcher(data)
    for term, count in counts.items():
        for n in range(count):
            watch(client, EMAIL, course(n), "C01", term)
    cycle(client)

    for term, sizes in ((FALL, [40] * 5 + [4]), (WINTER, [40, 40, 32])):
        groups = [codes for t, codes in client.fetcher.calls if t == term]
        assert [len(codes) for codes in groups] == sizes
        assert sorted(sum(groups, [])) == sorted(data[term])
    assert client.fetcher.timeouts == {timetable_client.FETCH_DETAILS_TIMEOUT_SECONDS}

    # Put together differently next time, so a slow course has other neighbours
    first_groups = {frozenset(codes) for codes in client.fetcher.groups}
    cycle(client)
    assert {frozenset(codes) for codes in client.fetcher.groups} != first_groups


def test_requests_are_sent_one_at_a_time(setup):
    client = setup(fall=6)
    for n in range(6):
        watch(client, EMAIL, course(n), "C01")
    running = []
    fetch = client.fetcher.fetch_course_details

    def fetch_alone(*args, **kwargs):
        assert not running
        running.append(1)
        try:
            return fetch(*args, **kwargs)
        finally:
            running.pop()

    client.fetcher.fetch_course_details = fetch_alone
    cycle(client)
    assert len(client.fetcher.calls) == 3
    assert set(statuses(client).values()) == {"notified"}


@pytest.mark.parametrize("raises", [False, True])
def test_failed_group_only_loses_its_own_courses(setup, outbox, raises):
    client = setup(fall=6)
    ids = [watch(client, f"s{n}@example.com", course(n), "C01") for n in range(6)]
    gone = watch(client, EMAIL, course(2), "C99")  # unknown while its group fails
    client.fetcher.failing = {course(2)}
    client.fetcher.raises = raises
    cycle(client)

    assert len(client.fetcher.calls) == 3  # the failed group isn't retried
    lost = {ids[2], ids[3], gone}
    assert statuses(client) == {
        i: "pending" if i in lost else "notified" for i in (*ids, gone)
    }
    assert snapshot_courses(client) == [course(n) for n in (0, 1, 4, 5)]
    assert client.consecutive_empty_cycles == 0

    client.fetcher.failing = set()
    cycle(client)
    assert statuses(client) == {**dict.fromkeys(ids, "notified"), gone: "error"}
    assert len(outbox.sent) == 6
    assert snapshot_courses(client) == [course(n) for n in range(6)]


@pytest.mark.parametrize("raises", [False, True])
def test_stops_early_when_everything_fails(setup, outbox, raises):
    client = setup(fall=8, winter=2)
    for n in range(8):
        watch(client, EMAIL, course(n), "C01")
    watch(client, EMAIL, course(0), "C99", WINTER)
    client.fetcher.failing = {course(n) for n in range(8)}
    client.fetcher.raises = raises

    for empty_cycles in (1, 2, 0):  # the third one in a row refreshes the session
        cycle(client)
        assert len(client.fetcher.calls) == timetable_client.MAX_FAILED_GROUPS_IN_A_ROW
        assert client.consecutive_empty_cycles == empty_cycles
    assert client.fetcher.refreshes == 1
    assert set(statuses(client).values()) == {"pending"}
    assert snapshot_courses(client) == []
    assert outbox.sent == []


def test_early_stop_keeps_what_was_found_and_moves_on_next_time(setup, outbox):
    client = setup(fall=10, winter=2)
    found = watch(client, EMAIL, course(0), "C01")
    skipped = watch(client, EMAIL, course(8), "C01")
    for n in (1, 2, 3, 4, 5, 6, 7, 9):
        watch(client, OTHER, course(n), "C01")
    winter = watch(client, OTHER, course(0), "C01", WINTER)
    client.fetcher.failing = {course(n) for n in range(2, 8)}
    cycle(client)

    assert client.fetcher.groups == [[course(n), course(n + 1)] for n in (0, 2, 4, 6)]
    assert client.consecutive_empty_cycles == 0
    assert statuses(client)[found] == "notified"
    assert statuses(client)[skipped] == statuses(client)[winter] == "pending"

    cycle(client)
    assert client.fetcher.calls[0][0] == WINTER
    assert statuses(client)[winter] == "notified"


def test_scattered_failures_do_not_stop_the_check(setup):
    client = setup(fall=12)
    ids = [watch(client, EMAIL, course(n), "C01") for n in range(12)]
    client.fetcher.failing = {course(n) for n in (0, 2, 6, 8)}
    cycle(client)
    assert len(client.fetcher.calls) == 6
    by_id = statuses(client)
    assert [n for n, i in enumerate(ids) if by_id[i] == "notified"] == [4, 5, 10, 11]


def test_missing_courses_sections_and_terms(setup):
    client = setup(fall=5)
    no_course = watch(client, EMAIL, "ZZZ 999", "C01")
    no_section = watch(client, EMAIL, course(1), "C99")
    no_term = watch(client, EMAIL, course(0), "C01", "3199999")
    fine = watch(client, EMAIL, course(4), "C01")
    cycle(client)
    assert client.fetcher.groups == [[course(1), course(4)], ["ZZZ 999"]]
    assert statuses(client) == {
        no_course: "pending",
        no_section: "error",
        no_term: "error",
        fine: "notified",
    }


def test_one_alert_for_openings_in_several_groups(setup, outbox):
    client = setup(fall=8, winter=2)
    for n in (0, 4, 6):  # the group in between fails
        watch(client, EMAIL, course(n), "C01")
    watch(client, EMAIL, course(1), "C01", WINTER)
    watch(client, OTHER, course(1), "C01")
    failed = watch(client, EMAIL, course(2), "C01")
    watch(client, OTHER, course(3), "C01")
    watch(client, OTHER, course(5), "C01")
    client.fetcher.failing = {course(2)}
    cycle(client)

    subjects = {e["email"]: e["subject"] for e in outbox.sent}
    assert len(outbox.sent) == 2
    assert "4 Sections Open" in subjects[EMAIL]
    assert "2 Sections Open" in subjects[OTHER]
    assert statuses(client)[failed] == "pending"


def test_alert_does_not_wait_for_groups_it_does_not_need(setup, outbox):
    client = setup(fall=6)
    watch(client, EMAIL, course(0), "C01")
    watch(client, EMAIL, course(2), "C01")
    watch(client, OTHER, course(1), "C01")
    for n in (3, 4, 5):
        watch(client, "third@example.com", course(n), "C01")
    queued_at_fetch = []
    client.fetcher.on_fetch = lambda term_id: queued_at_fetch.append(
        [task["email"] for task in client.notification_queue.queue]
    )
    cycle(client)
    assert queued_at_fetch == [[], [OTHER], [OTHER, EMAIL]]
    assert len(outbox.sent) == 3


def test_overlapping_checks_send_no_duplicates(setup, outbox):
    client = setup(fall=6)
    for n in range(6):
        watch(client, EMAIL, course(n), "C01")
    client._check_watched_courses()
    client._check_watched_courses()
    run_workers(client)
    cycle(client)
    [email] = outbox.sent
    assert "6 Sections Open" in email["subject"]
    assert set(statuses(client).values()) == {"notified"}
    assert all(row["notify_fail_count"] == 0 for row in rows(client).values())


def test_each_check_logs_one_summary(setup, caplog):
    client = setup(fall=12, seats=0)
    for n in range(12):
        watch(client, EMAIL, course(n), "C01")
    client.fetcher.failing = {course(n) for n in range(2, 8)}
    with caplog.at_level(logging.INFO):
        cycle(client)
    [summary] = [m for m in caplog.messages if "groups fetched" in m]
    assert (
        "1 of 6 groups fetched, 3 failed, 2 skipped, 2 of 12 courses covered" in summary
    )


@pytest.mark.parametrize("error", [requests.Timeout, requests.ConnectionError])
def test_failed_request_does_not_log_every_course(monkeypatch, caplog, error):
    fetcher = TimetableFetcher("https://timetable.invalid")
    codes = [course(n) for n in range(40)]

    def get(url, params, **kwargs):
        full_url = requests.Request("GET", url, params=params).prepare().url
        raise error(f"Failed for url: {full_url} (Caused by something)")

    monkeypatch.setattr(fetcher.session, "get", get)
    assert fetcher.fetch_course_details(FALL, codes, timeout=10) == {
        code: {} for code in codes
    }
    [message] = caplog.messages
    assert f"{course(2)} and 37 more" in message
    assert course(3) not in message.replace("-", " ")
    assert error is requests.Timeout or "(Caused by something)" in message
