"""What the page says about seat checks, emails and texts."""

import time

import pytest
from app import config
from conftest import PHONE
from test_log_stats import HOUR, check
from timetable_checker.email_quota import DailyQuota
from timetable_checker.sms_storage import SmsStorage

RESEND = "smtp.resend.com"
SES = "email-smtp.us-east-1.amazonaws.com"
MINUTE = 60


# --- Seat checks ---


def checks(get):
    return get("/api/health")["seat_checks"]


def test_checks_are_fine(get, db, log):
    for ago in (3 * HOUR, 60, 0):
        check(log, ago)
    data = checks(get)
    assert (data["level"], data["reason"]) == ("ok", None)
    assert data["last"]["courses_covered"] == 316
    assert [w["checks"] for w in data["windows"]] == [2, 3, 3]
    assert len(data["by_hour"]) == 24
    assert data["average_seconds"] == 28.5


@pytest.mark.parametrize(
    "ago, groups, courses, expected",
    [
        (MINUTE, "0 of 9", "0 of 316", ("error", "many_missed")),
        (MINUTE, "7 of 9", "250 of 316", ("warning", "some_missed")),
        (2 * HOUR, "0 of 9", "0 of 316", ("warning", "missed_earlier")),
    ],
)
def test_failing_checks(get, db, log, ago, groups, courses, expected):
    check(log, ago, groups, courses)
    if ago > HOUR:
        check(log)
    data = checks(get)
    assert (data["level"], data["reason"]) == expected


def test_no_check_for_a_while(get, db, log):
    assert checks(get)["reason"] == "late"  # and none at all
    check(log, 6 * MINUTE)
    assert (checks(get)["level"], checks(get)["reason"]) == ("error", "late")


# --- Email ---


def sent(log, provider, code=False, ago=0):
    alert = "MATH 1ZA3 LEC C01: 2 seats open (Jan 5, 2:05 PM)"
    subject = "Your Universeaty Access Code" if code else alert
    log(
        f"HTML Email successfully sent to a@b.ca with subject '{subject}' via {provider}",
        module="email_utils",
        ago=ago,
        thread="Thread-7 (send_auth_email)",
    )


def emails(get):
    return get("/api/health")["email"]


def test_only_gmail(get, db, log):
    sent(log, "Gmail")
    data = emails(get)
    assert data["providers"] == []
    assert (data["level"], data["backup"]["alerts"]) == ("ok", 1)


@pytest.fixture
def settings(monkeypatch, tmp_path):
    """Sets the main backend's .env."""
    path = tmp_path / "settings"
    monkeypatch.setattr(config, "LIMITS_PATH", str(path))
    return path.write_text


PRIMARY = f"""PRIMARY_SMTP_HOST={RESEND}
PRIMARY_SMTP_DAILY_LIMIT=5
PRIMARY_SMTP_AUTH_RESERVE=2 # codes
"""
SECONDARY = f"""SECONDARY_SMTP_HOST="{SES}"
SECONDARY_SMTP_DAILY_LIMIT=3
SECONDARY_SMTP_AUTH_RESERVE=0
"""


def skipped(data):
    return [p["skipped"] for p in data["providers"]]


@pytest.mark.parametrize("has_host", [True, False])
def test_daily_share(get, db, log, settings, has_host):
    settings(PRIMARY if has_host else PRIMARY.partition("\n")[2])
    quota = DailyQuota(RESEND, 5, db.path)
    for code in (True, False):
        quota.reserve()
        sent(log, RESEND, code)
    data = emails(get)
    [primary] = data["providers"]
    assert primary["name"] == RESEND
    assert (primary["used"], primary["alerts"], primary["codes"]) == (2, 1, 1)
    assert (primary["limit"], primary["alert_limit"]) == (5, 3)
    assert 0 < primary["resets_at"] - time.time() <= 24 * HOUR
    assert (data["level"], data["passed"], primary["skipped"]) == ("ok", 0, None)

    quota.reserve()
    data = emails(get)
    assert (data["level"], data["passed"]) == ("warning", 1)
    assert skipped(data) == ["daily_share_used"]


def test_paused_providers(get, db, log):
    DailyQuota(RESEND, 5, db.path).reserve()
    pause = "SMTP circuit breaker OPEN for {} after 5 consecutive failures. Pausing its sends for 180s."
    log(pause.format(RESEND), module="email_utils", level="ERROR")
    data = emails(get)
    assert (data["level"], skipped(data)) == ("warning", ["paused"])
    log(pause.format("Gmail"), module="email_utils", level="ERROR")
    data = emails(get)
    assert data["stopped"] and data["level"] == "error"
    assert data["problem_count"] == 2


def test_two_providers_before_gmail(get, db, log, settings):
    settings(SECONDARY + PRIMARY)
    data = emails(get)
    assert [(p["name"], p["limit"], p["alert_limit"]) for p in data["providers"]] == [
        (RESEND, 5, 3),
        (SES, 3, 3),
    ]
    assert (data["level"], data["passed"]) == ("ok", 0)

    for _ in range(3):
        DailyQuota(RESEND, 5, db.path).reserve()
        sent(log, RESEND)
    DailyQuota(SES, 3, db.path).reserve()
    sent(log, SES)
    data = emails(get)
    assert [(p["used"], p["alerts"]) for p in data["providers"]] == [(3, 3), (1, 1)]
    assert (data["passed"], skipped(data)) == (1, ["daily_share_used", None])

    # Gmail is used up, but there is another one left
    limit = "The sending limit of {} is reached. Pausing its sends for 900s."
    log(limit.format("Gmail"), module="email_utils", level="ERROR")
    data = emails(get)
    assert (data["level"], data["stopped"]) == ("warning", False)
    log(limit.format(SES), module="email_utils", level="ERROR")
    data = emails(get)
    assert (data["level"], data["stopped"], data["passed"]) == ("error", True, 2)
    assert skipped(data) == ["daily_share_used", "paused"]


@pytest.mark.parametrize(
    "last, expected",
    [
        (RESEND, [None, None]),
        (SES, ["last_email", None]),
        ("Gmail", ["last_email", "last_email"]),
    ],
)
def test_last_email_shows_who_did_not_take_it(get, db, log, settings, last, expected):
    settings(PRIMARY + SECONDARY)
    sent(log, last)
    data = emails(get)
    assert skipped(data) == expected
    assert data["passed"] == expected.count("last_email")


def test_same_host_twice_counts_once(get, db, log, settings):
    settings(PRIMARY + f"SECONDARY_SMTP_HOST={RESEND.upper()}\n")
    assert [p["name"] for p in emails(get)["providers"]] == [RESEND]


# --- Texts ---


def texts(get):
    return get("/api/health")["texts"]


def balance(log, dollars="14.20", ago=0):
    log(
        f"Text alerts: Twilio balance ${dollars}, $0.00 of $12.00 counted as spent.",
        module="sms_alerts",
        ago=ago,
    )


def record_texts(db, count, kind="alert", ago=60, cost=20_000):
    for _ in range(count):
        db.execute(
            "INSERT INTO sms_sends (kind, person, cost, sent_at) VALUES (?, 'x', ?, ?)",
            kind,
            cost,
            time.time() - ago,
        )


@pytest.fixture
def sms_db(db):
    SmsStorage(db.path)
    return db


def test_texts_are_on(get, sms_db, log):
    balance(log, ago=HOUR / 2)
    record_texts(sms_db, 2)
    record_texts(sms_db, 1, "code")  # from when people could sign in by phone
    data = texts(get)
    assert (data["state"], data["level"]) == ("on", "ok")
    assert (data["balance"]["dollars"], data["budget"], data["spent"]) == (
        14.2,
        12,
        0.06,
    )
    assert data["last_24h"] == {"alerts": 2, "alert_limit": 100}
    # $11.94 of the budget, and $14.20 less the $1 to keep and the $0.06 since then
    assert data["texts_left"] == 597
    for kind, count in (("alerts", 2), ("codes", 1)):
        assert sum(day[kind] for day in data["per_day"]) == count


def test_credit_that_lasts_only_days(get, sms_db, log):
    balance(log)
    record_texts(sms_db, 95, ago=30 * HOUR)
    record_texts(sms_db, 50, "code", ago=29 * HOUR, cost=0)  # can't be sent any more
    data = texts(get)
    assert 6 < data["days_left"] < 7  # 505 texts, and 95 in 30 hours
    assert (data["nearly_out"], data["level"]) == (True, "warning")


def test_texts_left_by_balance(get, sms_db, log):
    balance(log, "1.05")
    data = texts(get)
    assert (data["texts_left"], data["state"], data["level"]) == (2, "on", "warning")


def test_credit_is_used_up(get, sms_db, log):
    balance(log, "1.01")
    assert (texts(get)["state"], texts(get)["level"]) == ("used_up", "error")


@pytest.mark.parametrize("waiting, level", [(False, "warning"), (True, "error")])
def test_paused(get, sms_db, log, waiting, level):
    if waiting:
        sms_db.watch(phone=PHONE)
    balance(log)
    log("Text alerts are paused for 900 seconds after a failure.", "sms_alerts", ago=60)
    data = texts(get)
    assert (data["state"], data["level"]) == ("paused", level)
    assert data["only_by_text"] == waiting


def test_paused_without_a_balance_since_the_start(get, sms_db, log):
    balance(log, ago=90)
    log("Logging initialized. Level: INFO.", "logging_config", ago=60)
    log("Started 4 background email worker threads.", ago=10)
    log("Text alerts are on.", "sms_alerts", ago=10)
    assert texts(get)["state"] == "paused"


def test_turned_off_later(get, sms_db, log):
    balance(log, ago=90)
    log("Logging initialized. Level: INFO.", "logging_config", ago=60)
    log("Started 4 background email worker threads.", ago=10)
    assert (texts(get)["state"], texts(get)["level"]) == ("off", "off")


def test_off_because_of_a_setting(get, db, log):
    log("Text alerts are off: SMS_BUDGET_DOLLARS is bad.", "sms_alerts", level="ERROR")
    data = texts(get)
    assert (data["state"], data["level"]) == ("not_set_up", "warning")
    assert "SMS_BUDGET_DOLLARS" in data["off_reason"]


def test_daily_limit(get, sms_db, log):
    balance(log)
    record_texts(sms_db, 100)
    assert texts(get)["state"] == "daily_limit"


# --- Limits ---


def test_only_known_names_are_read_from_the_settings(tmp_path):
    path = tmp_path / "env"
    path.write_text(
        "TWILIO_API_KEY_SECRET=not-a-real-secret\nPASSWORD=x\n"
        "SMS_BUDGET_DOLLARS='7.5'\nexport SMS_COST_DOLLARS=0.03\n"
        "SMS_DAILY_LIMIT_ALL=many\n# SMS_MIN_BALANCE_DOLLARS=9\n"
        "PRIMARY_SMTP_HOST=smtp.example\nPRIMARY_SMTP_PASSWORD=x\n"
        "SECONDARY_SMTP_HOST=\n"
    )
    limits = config.read_limits(str(path))
    assert limits.pop("PRIMARY_SMTP_HOST") == "smtp.example"
    assert set(limits) == set(config.LIMIT_DEFAULTS)
    assert float(limits["SMS_BUDGET_DOLLARS"]) == 7.5
    assert float(limits["SMS_COST_DOLLARS"]) == 0.03
    assert limits["SMS_DAILY_LIMIT_ALL"] == 100
    assert limits["SMS_MIN_BALANCE_DOLLARS"] == 1
