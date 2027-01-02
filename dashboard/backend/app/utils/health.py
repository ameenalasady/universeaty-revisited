# dashboard/backend/app/utils/health.py
"""
How seat checks, emails and texts are doing, from the log and the database.

Times are in seconds since 1970, so that the page can show them in the viewer's time.
Each part has a `level`: "ok", "warning", "error", or "off" if there is nothing to judge.
"""

from collections import Counter
from datetime import datetime, timedelta

from app.utils.database import columns, rows, watches

MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR

# A check usually ends every minute or less, and a restart takes a minute or two
CHECKS_LATE_AFTER = 5 * MINUTE
# What is going on now is judged by this much time, so that it changes soon after a check
# breaks or works again. The share is of courses that no seats were fetched for.
CHECKS_RECENT = 30 * MINUTE
MANY_MISSED = 0.5
SOME_MISSED = 0.1

# The backend reads the balance twice an hour and, if that fails, tries every 5 minutes
TEXTS_SIGN_OF_LIFE = 40 * MINUTE
BALANCE_MAX_AGE = DAY
# The backend also subtracts texts from just before it read the balance
BALANCE_LAG = 10 * MINUTE
FEW_TEXTS_LEFT = 50
FEW_DAYS_LEFT = 7
CHART_DAYS = 14
RECENT_PROBLEMS = 5


def last_days(count, now):
    """The last days as "2026-12-31", ending today, in this machine's time zone."""
    today = datetime.fromtimestamp(now).date()
    return [str(today - timedelta(days=ago)) for ago in reversed(range(count))]


# --- Seat checks ---


def _missed(checks):
    """The average share of courses missed, or None without any checks."""
    return sum(c.missed for c in checks) / len(checks) if checks else None


def _checks_level(last, recent, day, now):
    if last is None or now - last.at > CHECKS_LATE_AFTER:
        return "error", "late"
    if recent >= MANY_MISSED:
        return "error", "many_missed"
    if recent >= SOME_MISSED:
        return "warning", "some_missed"
    if day >= SOME_MISSED:
        return "warning", "missed_earlier"
    return "ok", None


def seat_checks(log, now):
    checks = list(log.checks)
    last = log.last_check

    def since(seconds):
        return [c for c in checks if c.at > now - seconds]

    def window(hours):
        part = since(hours * HOUR)
        groups = sum(c.groups for c in part)
        fetched = sum(c.groups_fetched for c in part)
        return {
            "hours": hours,
            "checks": len(part),
            "ended_early": sum(c.failed for c in part),
            "groups": groups,
            "groups_missed": groups - fetched,
            "courses_missed_share": _missed(part),
        }

    level, reason = _checks_level(
        last, _missed(since(CHECKS_RECENT)) or 0, _missed(checks) or 0, now
    )
    seconds = [c.seconds for c in checks]
    this_hour = now // HOUR * HOUR
    by_hour = {}
    for check in checks:
        by_hour.setdefault(check.at // HOUR * HOUR, []).append(check)
    return {
        "level": level,
        "reason": reason,
        "last": last
        and {
            "at": last.at,
            "seconds": last.seconds,
            "failed": last.failed,
            "groups": last.groups,
            "groups_fetched": last.groups_fetched,
            "courses": last.courses,
            "courses_covered": last.courses_covered,
        },
        "average_seconds": sum(seconds) / len(seconds) if seconds else None,
        "longest_seconds": max(seconds, default=None),
        "windows": [window(hours) for hours in (1, 6, 24)],
        "by_hour": [
            {
                "start": start,
                "checks": len(by_hour.get(start, [])),
                "courses_missed_share": _missed(by_hour.get(start)),
            }
            for start in (this_hour - ago * HOUR for ago in reversed(range(24)))
        ],
    }


# --- Email ---


BACKUP = "Gmail"


def _providers_before_gmail(limits, counted, has_table):
    """Each provider's name, daily limit and limit for alerts, in the order of use."""
    found = [
        (which, limits[f"{which}_SMTP_HOST"])
        for which in ("PRIMARY", "SECONDARY")
        if f"{which}_SMTP_HOST" in limits
    ]
    if len({name.lower() for _, name in found}) < len(found):
        del found[1:]  # the main backend doesn't use the same host twice
    if not found and has_table:  # set up somewhere else, or not any more
        found = list(zip(("PRIMARY", "SECONDARY"), counted or [None], strict=False))
    providers = []
    for which, name in found:
        limit = int(limits[f"{which}_SMTP_DAILY_LIMIT"])
        reserve = int(limits[f"{which}_SMTP_AUTH_RESERVE"])
        providers.append((name, limit, max(limit - reserve, 0)))
    return providers


def email(log, conn, limits, now):
    midnight = now // DAY * DAY  # UTC, which is when Resend starts a new day
    has_table = bool(columns(conn, "email_provider_sends"))
    counted = {}
    if has_table:
        counted = {
            row["provider"]: row["count"]
            for row in conn.execute(
                "SELECT provider, COUNT(*) AS count FROM email_provider_sends "
                "WHERE sent_at >= ? GROUP BY provider",
                (midnight,),
            )
        }
    sent = Counter((e.provider, e.is_code) for e in log.emails if e.at >= midnight)
    last = next((e for e in reversed(log.emails) if e.at >= midnight), None)

    def paused_until(provider):
        until = log.provider_paused_until.get(provider, 0)
        return until if until > now else None

    providers = []
    was_passed = last is not None  # whether the last email got past this provider
    for name, limit, alert_limit in _providers_before_gmail(limits, counted, has_table):
        used = counted.get(name, 0)
        was_passed = was_passed and last.provider != name
        # Why alerts don't go through this provider now
        skipped = None
        if used >= alert_limit:
            skipped = "daily_share_used"
        elif paused_until(name):
            skipped = "paused"
        elif was_passed:
            skipped = "last_email"  # it must have failed, as it isn't used up
        providers.append(
            {
                "name": name,
                "limit": limit,
                "alert_limit": alert_limit,
                "used": used,
                "alerts": sent[name, False],
                "codes": sent[name, True],
                "resets_at": midnight + DAY,
                "paused_until": paused_until(name),
                "skipped": skipped,
            }
        )
    # How many providers alerts skip now. If it is all of them, Gmail is left.
    passed = next(
        (i for i, p in enumerate(providers) if not p["skipped"]), len(providers)
    )
    stopped = bool(passed == len(providers) and paused_until(BACKUP))

    problems = list(log.email_problems)
    not_sent = len(log.alerts_not_sent)
    # A problem that the next provider made up for is only listed
    level = "error" if stopped else "warning" if passed or not_sent else "ok"
    return {
        "level": level,
        "stopped": stopped,
        "passed": passed,
        "providers": providers,
        "backup": {
            "name": BACKUP,
            "alerts": sent[BACKUP, False],
            "codes": sent[BACKUP, True],
            "paused_until": paused_until(BACKUP),
        },
        "last_sent_at": log.emails[-1].at if log.emails else None,
        "alerts_not_sent": not_sent,
        "problem_count": len(problems),
        "problems": [p._asdict() for p in problems[: -RECENT_PROBLEMS - 1 : -1]],
    }


# --- Texts ---


def _texts_on(log):
    """Whether the backend has texts turned on, as far as the log tells."""
    if log.texts_on is not None:
        return log.texts_on
    return (
        log.texts_active_at is not None
        and log.last_at - log.texts_active_at < TEXTS_SIGN_OF_LIFE
    )


def _texts_state(log, texts_left, alerts, alert_limit, now):
    """Like SmsAlerts.refusal() in the main backend."""
    if not _texts_on(log):
        return "off"
    balance = log.balance
    if (
        log.texts_paused_until > now
        or balance is None
        or balance.at < (log.started_at or 0)
        or now - balance.at > BALANCE_MAX_AGE
    ):
        return "paused"
    if texts_left < 1:
        return "used_up"
    return "on" if alerts < alert_limit else "daily_limit"


def _texts_per_day(conn, now):
    counts = {
        (row["day"], row["kind"]): row["count"]
        for row in conn.execute(
            "SELECT date(sent_at, 'unixepoch', 'localtime') AS day, kind, "
            "COUNT(*) AS count FROM sms_sends WHERE sent_at > ? GROUP BY day, kind",
            (now - (CHART_DAYS + 1) * DAY,),
        )
    }
    return [
        {
            "date": day,
            "alerts": counts.get((day, "alert"), 0),
            "codes": counts.get((day, "code"), 0),
        }
        for day in last_days(CHART_DAYS, now)
    ]


def texts(log, conn, limits, now):
    # The main backend makes this table when texts are turned on for the first time
    if not columns(conn, "sms_sends"):
        return {
            "state": "not_set_up",
            "level": "warning" if log.texts_off_reason else "off",
            "off_reason": log.texts_off_reason,
        }

    def sends(since):
        return rows(
            conn,
            "SELECT COALESCE(SUM(kind = 'alert'), 0) AS alerts, "
            "COALESCE(SUM(cost), 0) / 1000000.0 AS dollars, MIN(sent_at) AS first_at "
            "FROM sms_sends WHERE sent_at > ?",
            (since,),
        )[0]

    balance = log.balance
    cost = float(limits["SMS_COST_DOLLARS"]) or 0.02
    # The log has the budget that is in use; a changed one needs a restart
    budget = balance.budget if balance else float(limits["SMS_BUDGET_DOLLARS"])
    min_balance = float(limits["SMS_MIN_BALANCE_DOLLARS"])
    spent = sends(0)["dollars"]
    money_left = budget - spent
    if balance:
        since_reading = sends(balance.at - BALANCE_LAG)["dollars"]
        money_left = min(money_left, balance.amount - since_reading - min_balance)
    texts_left = max(int(money_left / cost + 1e-6), 0)

    day, week = sends(now - DAY), sends(now - 7 * DAY)
    per_day = 0
    if week["alerts"]:
        per_day = week["alerts"] / max((now - week["first_at"]) / DAY, 1)
    days_left = texts_left / per_day if per_day else None

    limit = int(limits["SMS_DAILY_LIMIT_ALL"])
    state = _texts_state(log, texts_left, day["alerts"], limit, now)
    waiting = conn.execute(
        f"SELECT COUNT(*) FROM {watches(conn)} "
        "WHERE status = 'pending' AND contact = 'phone'"
    ).fetchone()[0]
    nearly_out = texts_left <= FEW_TEXTS_LEFT or (
        days_left is not None and days_left <= FEW_DAYS_LEFT
    )

    if state == "used_up" or (state in ("off", "paused") and waiting):
        level = "error"
    elif state == "off":
        level = "warning" if log.texts_off_reason else "off"
    elif state != "on" or nearly_out:
        level = "warning"
    else:
        level = "ok"
    problems = list(log.text_problems)
    return {
        "state": state,
        "level": level,
        "off_reason": log.texts_off_reason,
        "paused_until": log.texts_paused_until
        if log.texts_paused_until > now
        else None,
        "nearly_out": nearly_out,
        "balance": balance and {"dollars": balance.amount, "at": balance.at},
        "min_balance": min_balance,
        "budget": budget,
        "spent": spent,
        "texts_left": texts_left,
        "days_left": days_left,
        "last_24h": {"alerts": day["alerts"], "alert_limit": limit},
        "per_day": _texts_per_day(conn, now),
        "only_by_text": waiting,
        "problem_count": len(problems),
        "problems": [p._asdict() for p in problems[: -RECENT_PROBLEMS - 1 : -1]],
    }
