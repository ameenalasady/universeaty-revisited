# src/timetable_checker/sms_settings.py
"""Settings for text messages. See backend/SMS_SETUP.md."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from . import config  # noqa: F401 - loads .env
from .phone_numbers import normalize_canadian_number

# Money is counted in millionths of a dollar, so that sums are exact
MICROS = 1_000_000


@dataclass(frozen=True)
class SmsSettings:
    account_sid: str
    api_key_sid: str
    api_key_secret: str
    from_number: str
    # Most to spend on texts in total, and what one text is assumed to cost
    budget: int
    cost_per_text: int
    # Texts stop when the Twilio balance falls below this
    min_balance: int
    # Alerts to one number in 24 hours and in total, and to everyone in 24 hours
    daily_limit: int
    total_limit: int
    daily_limit_all: int
    # Pending watches that can have the same number
    watch_limit: int
    # Sign-in codes to one number and to everyone, in 24 hours
    sign_in_limit: int
    sign_in_limit_all: int

    def __repr__(self) -> str:
        return "SmsSettings(...)"  # keeps the secret out of logs and tracebacks


def load_sms_settings(
    env: Mapping[str, str] = os.environ,
) -> tuple[SmsSettings | None, list[str]]:
    """
    Returns the settings, or None if texts are off, and what is wrong with them.
    A value that isn't understood turns texts off: a guess could cost money.
    """
    problems = []

    def text(name: str, pattern: str) -> str:
        value = env.get(name, "").strip()
        if not value:
            problems.append(f"{name} is missing")
        elif not re.fullmatch(pattern, value):
            problems.append(f"{name} does not look right")
        return value

    def dollars(name: str, default: str) -> int:
        try:
            amount = Decimal(env.get(name, "").strip() or default)
            if amount.is_finite() and amount > 0 and amount * MICROS % 1 == 0:
                return int(amount * MICROS)
        except InvalidOperation:
            pass
        problems.append(f"{name} is not an amount above 0")
        return 0

    def count(name: str, default: int) -> int:
        value = env.get(name, "").strip() or str(default)
        if value.isdecimal():
            return int(value)
        problems.append(f"{name} is not a whole number")
        return 0

    account_sid = text("TWILIO_ACCOUNT_SID", "AC[0-9a-fA-F]{32}")
    api_key_sid = text("TWILIO_API_KEY_SID", "SK[0-9a-fA-F]{32}")
    api_key_secret = text("TWILIO_API_KEY_SECRET", r"\S+")
    from_number = normalize_canadian_number(text("TWILIO_FROM_NUMBER", ".+"))
    if env.get("TWILIO_FROM_NUMBER", "").strip() and not from_number:
        problems.append("TWILIO_FROM_NUMBER is not a Canadian local number")

    settings = SmsSettings(
        account_sid=account_sid,
        api_key_sid=api_key_sid,
        api_key_secret=api_key_secret,
        from_number=from_number or "",
        budget=dollars("SMS_BUDGET_DOLLARS", "12"),
        cost_per_text=dollars("SMS_COST_DOLLARS", "0.02"),
        min_balance=dollars("SMS_MIN_BALANCE_DOLLARS", "1"),
        daily_limit=count("SMS_DAILY_LIMIT", 3),
        total_limit=count("SMS_TOTAL_LIMIT", 15),
        daily_limit_all=count("SMS_DAILY_LIMIT_ALL", 100),
        watch_limit=count("SMS_WATCH_LIMIT", 2),
        sign_in_limit=count("SMS_SIGN_IN_LIMIT", 3),
        sign_in_limit_all=count("SMS_SIGN_IN_LIMIT_ALL", 30),
    )
    if not any(v.strip() for k, v in env.items() if k.startswith("TWILIO_")):
        return None, []  # not set up, which is fine
    return (None if problems else settings), problems
