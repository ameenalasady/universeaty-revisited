"""
Watches with only a phone number, which could be made until January 2027. They go on by
text, and a new watch with an email address and the same number doesn't touch them. What
they share with other watches is in test_sms_alerts.py. See PHONE_ONLY_PREFIX in
request_storage.py for when all of this can be removed.
"""

# ruff: noqa: F401, F811 - the fixtures are imported and used as arguments

import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from timetable_checker import api, email_utils
from timetable_checker.alert_links import create_stop_token
from timetable_checker.request_storage import RequestStorage

from .alert_helpers import (
    FALL,
    WINTER,
    expire_backoff,
    old_phone_watch,
    rows,
    run_workers,
    statuses,
    watch,
)
from .test_sms_alerts import (
    COURSE,
    FULL,
    OTHER,
    OTHER_PHONE,
    PHONE,
    STUDENT,
    ask,
    ask_for_all,
    client,
    http,
    make_sms,
    outbox,
    run_cycle,
    saved,
    send_texts,
    sign_in,
    spend,
    twilio,
    two_each,
    whole_database,
)


@pytest.fixture
def old(two_each):
    """A number on two old watches, which is as many as it could be on."""
    for section in ("C01", "C02"):
        old_phone_watch(api.client.db_path, PHONE, COURSE, section)
    return two_each


OLD = [(None, PHONE, "pending_text")] * 2


# --- Next to new watches ---


def test_they_take_no_places(old):
    for section in ("C01", "C03"):
        response = ask(old, section, email=STUDENT, phone=PHONE)
        assert response.status_code == 201
        assert "by email only" not in response.json["message"]
    assert "by email only" in ask(old, "C02", email=STUDENT, phone=PHONE).text
    assert saved(api.client) == [
        *OLD,
        (STUDENT, PHONE, "pending"),
        (STUDENT, PHONE, "pending"),
        (STUDENT, None, "pending"),
    ]


def test_they_take_no_places_of_all_sections(old):
    response = ask_for_all(old, FULL[:2], email=STUDENT, phone=PHONE)
    assert response.status_code == 201
    assert ask_for_all(old, FULL, email=OTHER, phone=PHONE).status_code == 400
    assert saved(api.client) == [*OLD, *[(STUDENT, PHONE, "pending")] * 2]


def test_nobody_else_sees_or_changes_them(old):
    """Not even someone who enters the number with their own address."""
    before = rows(api.client)
    response = ask(old, "C01", email=STUDENT, phone=PHONE)
    assert "new watch request" in response.json["message"]
    sign_in(old)
    assert [w["id"] for w in old.get("/user/watches").json] == [3]
    for request_id in before:
        assert old.delete(f"/user/watches/{request_id}").status_code == 404
    assert old.delete("/user/sms").status_code == 200
    old.post("/alerts/stop", json={"token": create_stop_token(STUDENT)})
    assert old.delete("/user/watches/3").status_code == 200
    after = rows(api.client)
    assert {request_id: after[request_id] for request_id in before} == before


def test_answers_do_not_tell_that_there_are_any(old):
    answers = [
        ask(old, "C01", email=email, phone=phone).json["message"]
        for email, phone in ((STUDENT, PHONE), (OTHER, OTHER_PHONE))
    ]
    assert answers[0].replace("ID: 3", "ID: 4") == answers[1]


# --- One text for an opening ---


def both(client):
    """An old watch and one with an email address, of the same section."""
    return (
        watch(client, None, COURSE, "C01", phone=PHONE),
        watch(client, STUDENT, COURSE, "C01", phone=PHONE),
    )


def test_one_text_if_both_are_alerted_together(client, twilio, outbox):
    both(client)
    for _ in range(3):
        run_cycle(client)
    assert (len(outbox.sent), len(twilio.texts)) == (1, 1)
    assert set(statuses(client).values()) == {"notified"}


@pytest.mark.parametrize("how", ["failed", "paused"])
def test_one_text_if_the_email_comes_later(client, twilio, outbox, how):
    old, new = both(client)
    outbox.result = how != "failed"
    with patch.object(email_utils, "is_smtp_circuit_open", lambda: how == "paused"):
        run_cycle(client)
    assert statuses(client) == {old: "notified", new: "pending"}
    outbox.result = True
    expire_backoff(client)
    run_cycle(client)
    assert statuses(client)[new] == "notified"
    assert (len(outbox.sent), len(twilio.texts)) == (1, 1)


def test_one_text_if_the_email_takes_longer_than_a_cycle(client, twilio, outbox):
    both(client)
    client._check_watched_courses()
    client._check_watched_courses()  # the first email is still waiting
    send_texts(client)
    run_workers(client)
    send_texts(client)
    assert (len(outbox.sent), len(twilio.texts)) == (1, 1)
    assert set(statuses(client).values()) == {"notified"}


def test_one_text_if_the_old_watch_has_to_wait(client, twilio, outbox):
    """It was refused before, so it backs off while the other one is alerted."""
    old = watch(client, None, COURSE, "C01", phone=PHONE)
    twilio.refuse(99999)
    run_cycle(client)
    assert statuses(client) == {old: "pending_text"}
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    twilio.send_reply = (201, {})
    run_cycle(client)
    assert set(statuses(client).values()) == {"notified"}
    expire_backoff(client)
    run_cycle(client)
    assert len(twilio.texts) == 2  # with the refused one


def test_one_text_if_the_first_was_over_a_limit(client, twilio, outbox):
    old, new = both(client)
    spend(client, PHONE, 3, age=60)
    run_cycle(client)
    assert statuses(client) == {old: "pending_text", new: "notified"}
    assert not twilio.texts
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        conn.execute("UPDATE sms_sends SET sent_at = sent_at - 86401")
    for _ in range(2):
        run_cycle(client)
    assert set(statuses(client).values()) == {"notified"}
    assert len(twilio.texts) == 1


def test_refused_text_about_both(client, twilio, outbox):
    """The old watch tries again later, as it has no email."""
    old, new = both(client)
    twilio.refuse(99999)
    run_cycle(client)
    assert statuses(client) == {old: "pending_text", new: "notified"}
    twilio.send_reply = (201, {})
    expire_backoff(client)
    run_cycle(client)
    assert statuses(client)[old] == "notified"
    assert len(twilio.texts) == 2


def test_text_that_does_not_cover_an_old_watch(client, twilio, outbox):
    """The other watch of its section is cancelled while the text is waiting."""
    old = watch(client, None, COURSE, "C01", phone=PHONE)
    twilio.refuse(99999)
    run_cycle(client)
    twilio.send_reply = (201, {})
    new = watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    watch(client, STUDENT, COURSE, "C02", phone=PHONE)
    client._check_watched_courses()
    run_workers(client)
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        conn.execute("UPDATE watch_requests SET phone = NULL WHERE id = ?", (new,))
    send_texts(client)
    assert "C02" in twilio.texts[-1]["Body"] and "C01" not in twilio.texts[-1]["Body"]
    assert statuses(client)[old] == "pending_text"


def test_other_openings_are_still_texted(client, twilio, outbox):
    both(client)
    outbox.result = False
    run_cycle(client)  # only the old one
    assert len(twilio.texts) == 1
    outbox.result = True
    expire_backoff(client)
    watch(client, STUDENT, COURSE, "C02", phone=PHONE)  # another section
    watch(client, OTHER, COURSE, "C01", phone=OTHER_PHONE)  # another number
    run_cycle(client)
    later = {text["To"]: text["Body"] for text in twilio.texts[1:]}
    assert later.keys() == {PHONE, OTHER_PHONE} and len(twilio.texts) == 3
    assert "C02" in later[PHONE] and "C01" not in later[PHONE]


def test_watching_the_section_again_later(client, twilio, outbox):
    """The next opening is a new one, also for a number that was on an old watch."""
    watch(client, None, COURSE, "C01", phone=PHONE)
    run_cycle(client)
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        conn.execute("UPDATE watch_requests SET notified_at = '2026-12-02T00:00:00'")
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    run_cycle(client)
    assert (len(outbox.sent), len(twilio.texts)) == (1, 2)


# --- How they end ---


def test_stop_cancels_them(client, twilio, outbox):
    both(client)
    watch(client, None, COURSE, "C02", phone=PHONE)
    twilio.refuse(21610)
    run_cycle(client)
    assert statuses(client) == {1: "cancelled", 2: "notified", 3: "cancelled"}
    assert PHONE not in whole_database(client.db_path)
    run_cycle(client)
    assert len(twilio.texts) == 1


def test_starting_changes_none_of_them(tmp_path, twilio):
    path = str(tmp_path / "watches.db")
    RequestStorage(path)
    for section, term, status in [
        ("C01", WINTER, "pending_text"),
        ("C02", WINTER, "pending_text"),
        ("C03", WINTER, "cancelled"),
        ("C04", WINTER, "notified"),
        ("C05", FALL, "pending_text"),
    ]:
        old_phone_watch(path, PHONE, COURSE, section, term, status)

    def watches():
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute("SELECT * FROM watch_requests").fetchall()

    before = watches()
    for _ in range(2):
        storage = RequestStorage(path)
        make_sms(path)._storage.clean_up()
        assert watches() == before
    pending = storage.get_pending_requests()
    assert [(r["email"], r["phone"]) for r in pending] == [(None, PHONE)] * 3
