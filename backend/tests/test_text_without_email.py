"""
Texts while emails can't be sent: one goes out for the opening, the watch stays pending,
and the email follows later without another text.
"""

# ruff: noqa: F401, F811 - the fixtures are imported and used as arguments

import logging
import sqlite3
import threading
from contextlib import closing
from unittest.mock import patch

import pytest

from timetable_checker import email_utils, twilio_api
from timetable_checker.sms_alerts import SmsAlerts

from .alert_helpers import (
    FALL,
    expire_backoff,
    make_client,
    rows,
    run_workers,
    statuses,
    watch,
)
from .test_sms_alerts import (
    COURSE,
    OTHER,
    OTHER_PHONE,
    PHONE,
    STUDENT,
    alert,
    budget_used,
    client,
    daily_limit,
    daily_limit_for_all,
    ledger,
    make_sms,
    no_balance,
    outbox,
    run_cycle,
    send_texts,
    spend,
    twilio,
)


@pytest.fixture(autouse=True)
def gmail(monkeypatch):
    """The only provider, so that emails stop when it is paused."""
    provider = email_utils._Provider("Gmail", "", 1, None, None, None, True)
    monkeypatch.setattr(email_utils, "_providers", [provider])
    return provider


def pause_emails(gmail, outbox):
    """The sending limit was reached a while ago."""
    gmail.circuit.record_sending_limit()


def reach_limit(gmail, outbox):
    """The next email is the one that the limit is reached with."""
    outbox.result = False
    outbox.before_send = lambda email: gmail.circuit.record_sending_limit()


def fail(gmail, outbox):
    outbox.result = False


def lose_connection(gmail, outbox):
    outbox.result = OSError("down")


def resume_emails(client, gmail, outbox):
    outbox.result, outbox.before_send = True, lambda email: None
    gmail.circuit.record_success()
    expire_backoff(client)


def restart(client, tmp_path):
    """A new process with the same database."""
    new = make_client(tmp_path, client.fetcher.seats)
    new.sms = make_sms(new.db_path)
    return new


def set_seats(client, seats, *sections):
    for section in sections:
        client.fetcher.seats[FALL][COURSE][section] = seats


@pytest.mark.parametrize("stop", [pause_emails, reach_limit, fail, lose_connection])
def test_one_text_now_and_the_email_later(
    client, twilio, outbox, gmail, tmp_path, stop
):
    stop(gmail, outbox)
    assert alert(client, "C01") == "pending"
    assert [text["To"] for text in twilio.texts] == [PHONE]
    assert "C01" in twilio.texts[0]["Body"]

    for _ in range(3):
        expire_backoff(client)
        run_cycle(client)
    client = restart(client, tmp_path)
    for _ in range(3):
        expire_backoff(client)
        run_cycle(client)
    assert statuses(client) == {1: "pending"}
    assert rows(client)[1]["phone"] == PHONE

    resume_emails(client, gmail, outbox)
    for _ in range(2):
        run_cycle(client)
    assert statuses(client) == {1: "notified"}
    assert (len(outbox.sent), len(twilio.texts)) == (1, 1)
    assert ledger(client) == [20_000]


def test_seat_that_closes_and_opens_again(client, twilio, outbox, gmail):
    pause_emails(gmail, outbox)
    alert(client, "C01")
    for seats in (0, 2, 0, 1):
        set_seats(client, seats, "C01")
        run_cycle(client)
    assert len(twilio.texts) == 1

    set_seats(client, 0, "C01")
    resume_emails(client, gmail, outbox)
    run_cycle(client)
    assert statuses(client) == {1: "pending"} and not outbox.sent
    set_seats(client, 1, "C01")
    run_cycle(client)
    assert statuses(client) == {1: "notified"}
    assert (len(outbox.sent), len(twilio.texts)) == (1, 1)


def test_paused_emails_are_not_tried(client, twilio, outbox, gmail):
    tried = []
    outbox.before_send = tried.append
    pause_emails(gmail, outbox)
    alert(client, "C01")
    row = rows(client)[1]
    assert not tried
    assert (row["notify_fail_count"], row["last_notify_attempt_at"]) == (0, None)
    assert row["last_checked_at"] and not row["notified_at"]


def test_no_text_without_a_number(client, twilio, outbox, gmail):
    pause_emails(gmail, outbox)
    assert alert(client, "C01", phone=None) == "pending"
    assert not twilio.texts


@pytest.mark.parametrize("stop", [pause_emails, reach_limit, fail])
def test_one_text_for_several_sections(client, twilio, outbox, gmail, stop):
    """Of two addresses, and an old watch that only texts."""
    stop(gmail, outbox)
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    watch(client, STUDENT, "COMPSCI 1JC3", "C01", phone=PHONE)
    watch(client, OTHER, COURSE, "C02", phone=PHONE)
    watch(client, OTHER, COURSE, "C03", phone=OTHER_PHONE)
    watch(client, None, "COMPSCI 1JC3", "C02", phone=PHONE)
    with patch("timetable_checker.timetable_client.FETCH_DETAILS_GROUP_SIZE", 1):
        for _ in range(3):
            expire_backoff(client)
            run_cycle(client)
    texts = {text["To"]: text["Body"] for text in twilio.texts}
    assert len(twilio.texts) == len(texts) == 2
    for part in ("COMPSCI 1JC3 LEC", "LEC C01 (3)", "LEC C02 (1)", " and 2 more."):
        assert part in texts[PHONE]
    assert "C03" in texts[OTHER_PHONE]
    assert statuses(client) == dict.fromkeys((1, 2, 3, 4), "pending") | {5: "notified"}


def test_only_new_openings_are_texted(client, twilio, outbox, gmail):
    set_seats(client, 0, "C02")
    watch(client, STUDENT, COURSE, "C02", phone=PHONE)
    pause_emails(gmail, outbox)
    alert(client, "C01")
    set_seats(client, 1, "C02")
    resume_emails(client, gmail, outbox)
    run_cycle(client)
    assert len(outbox.sent) == 1
    assert "C01" in outbox.sent[0]["text"] and "C02" in outbox.sent[0]["text"]
    assert len(twilio.texts) == 2
    assert "C02" in twilio.texts[1]["Body"] and "C01" not in twilio.texts[1]["Body"]


def test_email_that_takes_longer_than_a_cycle(client, twilio, outbox, gmail):
    """It is still on its way when another one reaches the limit."""
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    client._check_watched_courses()
    pause_emails(gmail, outbox)
    client._check_watched_courses()
    send_texts(client)
    run_workers(client)
    send_texts(client)
    assert statuses(client) == {1: "notified"}
    assert (len(outbox.sent), len(twilio.texts)) == (1, 1)


# --- No text ---


@pytest.mark.parametrize(
    "end",
    [
        lambda client: client.storage.cancel_request(STUDENT, 1),
        lambda client: client.storage.stop_pending_watches(lambda email: True),
        lambda client: client.storage.remove_phones(STUDENT),
    ],
)
@pytest.mark.parametrize("queued", [False, True])
def test_stopped_by_the_person(client, twilio, outbox, gmail, end, queued):
    pause_emails(gmail, outbox)
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    if queued:
        client._check_watched_courses()
        assert client.sms._queue.qsize() == 1
    end(client)
    run_cycle(client)
    assert not twilio.texts


def test_stopped_just_before_sending(client, twilio, outbox, gmail):
    """While the delivery of the last text is looked up, which can take some time."""
    pause_emails(gmail, outbox)
    for section in ("C01", "C02"):
        watch(client, STUDENT, COURSE, section, phone=PHONE)
    with patch.object(
        client.sms,
        "_check_last_text",
        lambda phone: client.storage.cancel_request(STUDENT, 1) and 0,
    ):
        run_cycle(client)
    [text] = twilio.texts
    assert "C02" in text["Body"] and "C01" not in text["Body"]


def test_already_notified(client, twilio, outbox, gmail):
    alert(client, "C01")
    pause_emails(gmail, outbox)
    run_cycle(client)
    assert len(twilio.texts) == 1


def texts_off(client, twilio):
    client.sms = SmsAlerts(client.db_path)


@pytest.mark.parametrize(
    "block", [daily_limit, daily_limit_for_all, budget_used, no_balance, texts_off]
)
@pytest.mark.parametrize("stop", [pause_emails, reach_limit, fail])
def test_texts_that_are_not_possible(
    client, twilio, outbox, gmail, caplog, block, stop
):
    caplog.set_level(logging.INFO)
    block(client, twilio)
    stop(gmail, outbox)
    caplog.clear()
    assert alert(client, "C01") == "pending"
    for _ in range(3):
        expire_backoff(client)
        run_cycle(client)
    assert not twilio.texts
    assert not [r for r in caplog.records if r.name.endswith("sms_alerts")]
    assert rows(client)[1]["phone"] == PHONE
    resume_emails(client, gmail, outbox)
    run_cycle(client)
    assert statuses(client) == {1: "notified"}
    assert len(outbox.sent) == 1 and not twilio.texts


def test_text_follows_when_the_limit_is_over(client, twilio, outbox, gmail):
    pause_emails(gmail, outbox)
    spend(client, PHONE, 3, age=60)
    alert(client, "C01")
    assert not twilio.texts
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        conn.execute("UPDATE sms_sends SET sent_at = sent_at - 86401")
    for _ in range(2):
        run_cycle(client)
    assert len(twilio.texts) == 1


def test_number_that_had_all_its_texts(client, twilio, outbox, gmail):
    """It is removed, as after an email, and the watch goes on by email."""
    pause_emails(gmail, outbox)
    spend(client, PHONE, 15)
    assert alert(client, "C01") == "pending"
    assert rows(client)[1]["phone"] is None and not twilio.texts


# --- Answers from Twilio ---


@pytest.mark.parametrize("code", [99999, 21610, 21614])
def test_refused_text_is_not_tried_again(client, twilio, outbox, gmail, code):
    pause_emails(gmail, outbox)
    twilio.refuse(code)
    for _ in range(3):
        run_cycle(client)
    alert(client, "C01")
    for _ in range(3):
        run_cycle(client)
    assert len(twilio.texts) == 1 and ledger(client) == []
    row = rows(client)[1]
    assert row["status"] == "pending" and row["notify_fail_count"] == 0
    assert row["phone"] == (PHONE if code == 99999 else None)
    resume_emails(client, gmail, outbox)
    run_cycle(client)
    assert statuses(client) == {1: "notified"} and len(twilio.texts) == 1


def test_account_problem_is_tried_again_after_the_pause(client, twilio, outbox, gmail):
    pause_emails(gmail, outbox)
    twilio.refuse(20003, 401)
    alert(client, "C01")
    run_cycle(client)
    assert len(twilio.texts) == 1 and ledger(client) == []
    twilio.send_reply = (201, {})
    client.sms._paused_until = 0
    for _ in range(3):
        run_cycle(client)
    assert len(twilio.texts) == 2 and ledger(client) == [20_000]


def test_lost_answer_is_not_repeated(client, twilio, outbox, gmail):
    pause_emails(gmail, outbox)
    twilio.send_reply = (None, None)
    alert(client, "C01")
    client.sms._paused_until = 0
    run_cycle(client)
    assert len(twilio.texts) == 1 and ledger(client) == [20_000]


def test_crash_while_sending(client, twilio, outbox, gmail, tmp_path):
    pause_emails(gmail, outbox)
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    with (
        patch.object(twilio_api, "send_message", side_effect=SystemExit),
        pytest.raises(SystemExit),
    ):
        run_cycle(client)
    client = restart(client, tmp_path)
    run_cycle(client)
    assert not twilio.texts and ledger(client) == [20_000]


def test_restart_before_a_queued_text_is_sent(client, twilio, outbox, gmail, tmp_path):
    pause_emails(gmail, outbox)
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    client._check_watched_courses()
    client = restart(client, tmp_path)
    run_cycle(client)
    assert len(twilio.texts) == 1


def test_competing_senders(client, twilio, outbox, gmail):
    """Workers, and two instances that stand in for two processes."""
    pause_emails(gmail, outbox)
    for section in ("C01", "C02"):
        watch(client, STUDENT, COURSE, section, phone=PHONE)
    for _ in range(8):
        client._check_watched_courses()
    tasks = [client.sms._queue.get() for _ in range(8)]
    instances = [client.sms, make_sms(client.db_path)]
    start = threading.Barrier(len(tasks))

    def send(i, task):
        start.wait()
        instances[i % 2]._send_alert(*task)

    threads = [
        threading.Thread(target=send, args=(i, task)) for i, task in enumerate(tasks)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(twilio.texts) == 1 and ledger(client) == [20_000]


# --- Watching again ---


@pytest.mark.parametrize("end", ["cancelled", "notified", "texts stopped"])
def test_watching_again_allows_a_text_again(client, twilio, outbox, gmail, end):
    pause_emails(gmail, outbox)
    alert(client, "C01")
    if end == "cancelled":
        client.storage.cancel_request(STUDENT, 1)
    elif end == "notified":
        resume_emails(client, gmail, outbox)
        run_cycle(client)
        pause_emails(gmail, outbox)
    else:
        client.storage.remove_phones(STUDENT)
    for _ in range(2):
        run_cycle(client)
    assert len(twilio.texts) == 1
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    expire_backoff(client)
    for _ in range(2):
        run_cycle(client)
    assert statuses(client) == {1: "pending"}
    assert len(twilio.texts) == 2


def test_asking_for_a_pending_watch_again_changes_nothing(
    client, twilio, outbox, gmail
):
    pause_emails(gmail, outbox)
    alert(client, "C01")
    client.storage.add_or_update_batch_requests(
        STUDENT,
        FALL,
        COURSE,
        [{"section_key": f"{COURSE}-C01", "section_display": "LEC C01"}],
        PHONE,
    )
    run_cycle(client)
    assert len(twilio.texts) == 1


# --- The database ---


def test_watches_from_before_the_update(client, twilio, outbox, gmail, tmp_path):
    """A pending one gets its text, and one that was alerted doesn't get another."""
    watch(client, STUDENT, COURSE, "C01", phone=PHONE)
    run_cycle(client)
    watch(client, OTHER, COURSE, "C02", phone=OTHER_PHONE)
    with closing(sqlite3.connect(client.db_path)) as conn, conn:
        (schema,) = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'watch_requests'"
        ).fetchone()
        old_schema = schema.replace(", texted_at TIMESTAMP", "")
        assert old_schema != schema
        conn.execute("ALTER TABLE watch_requests RENAME TO new")
        conn.execute(old_schema)
        names = [row[1] for row in conn.execute("PRAGMA table_info(watch_requests)")]
        conn.execute(f"INSERT INTO watch_requests SELECT {', '.join(names)} FROM new")
        conn.execute("DROP TABLE new")
    pause_emails(gmail, outbox)
    client = restart(client, tmp_path)
    assert {row["texted_at"] for row in rows(client).values()} == {None}
    for _ in range(2):
        run_cycle(client)
    assert [text["To"] for text in twilio.texts] == [PHONE, OTHER_PHONE]
    assert statuses(client) == {1: "notified", 2: "pending"}


def test_manage_page_data(client, twilio, outbox, gmail):
    pause_emails(gmail, outbox)
    alert(client, "C01")
    [shown] = client.storage.get_requests_by_email(STUDENT)
    assert (shown["status"], shown["notified_at"]) == ("pending", None)
    assert shown["phone_digits"] == PHONE[-2:]
