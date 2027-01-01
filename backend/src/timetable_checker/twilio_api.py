# src/timetable_checker/twilio_api.py
"""
The three Twilio REST calls that text alerts need: send a message, look one up, and read
the balance. None of them retries, because Twilio has no way to recognise a repeated
request and would send and charge twice.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum, auto

import requests

from .sms_settings import MICROS, SmsSettings

log = logging.getLogger(__name__)

API_URL = "https://api.twilio.com"
TIMEOUT_SECONDS = (5, 10)  # connect, read

# A text that is still waiting at Twilio after this long isn't sent
VALIDITY_SECONDS = 600

UNSUBSCRIBED = 21610  # the person replied STOP
# The number can't get texts: invalid, not a mobile number, can't be reached from ours,
# and landline
_BAD_NUMBER_CODES = {21211, 21217, 21612, 21614, 30006}
# Something is wrong with our account or number, so nobody can get texts: no login,
# country turned off, "from" number not usable, recipient not verified (trial account or
# no compliance profile), account suspended
_ACCOUNT_CODES = {20003, 20005, 21408, 21606, 21608, 21659, 21660, 30002}


class Outcome(Enum):
    ACCEPTED = auto()
    UNSUBSCRIBED = auto()
    BAD_NUMBER = auto()
    REJECTED = auto()  # refused for another reason, so not sent and not charged
    ACCOUNT_PROBLEM = auto()  # also not sent, and the next one won't be either
    UNKNOWN = auto()  # may have been sent and charged


@dataclass(frozen=True)
class SendResult:
    outcome: Outcome
    sid: str | None = None
    segments: int = 1


def classify_error(code: int | None) -> Outcome:
    if code == UNSUBSCRIBED:
        return Outcome.UNSUBSCRIBED
    if code in _BAD_NUMBER_CODES:
        return Outcome.BAD_NUMBER
    if code in _ACCOUNT_CODES:
        return Outcome.ACCOUNT_PROBLEM
    return Outcome.REJECTED


def _request(
    settings: SmsSettings, method: str, resource: str, data: dict | None = None
) -> tuple[int, dict]:
    """Returns the status and JSON body. Raises requests.RequestException."""
    # A new connection each time: a reused one can turn out to be closed after the
    # message was handed over, which looks the same as a lost reply.
    response = requests.request(
        method,
        f"{API_URL}/2010-04-01/Accounts/{settings.account_sid}/{resource}.json",
        auth=(settings.api_key_sid, settings.api_key_secret),
        data=data,
        timeout=TIMEOUT_SECONDS,
        allow_redirects=False,
    )
    try:
        body = response.json()
    except ValueError:
        body = {}
    return response.status_code, body if isinstance(body, dict) else {}


def send_message(settings: SmsSettings, to: str, text: str) -> SendResult:
    """Sends one text. Never raises for anything Twilio or the network does."""
    try:
        status, body = _request(
            settings,
            "POST",
            "Messages",
            {
                "To": to,
                "From": settings.from_number,
                "Body": text,
                "ValidityPeriod": VALIDITY_SECONDS,
            },
        )
    except requests.RequestException as e:
        # Only the type: the message can contain the address, with the account in it
        log.warning(f"Twilio: no answer to a text ({type(e).__name__}).")
        return SendResult(Outcome.UNKNOWN)

    if 200 <= status < 300:
        segments = body.get("num_segments")
        return SendResult(
            Outcome.ACCEPTED,
            sid=body.get("sid"),
            segments=int(segments) if str(segments).isdecimal() else 1,
        )
    code = body.get("code")
    # Twilio's error text is left out because it can contain the phone number
    log.warning(f"Twilio: text not accepted (HTTP {status}, error {code}).")
    if not 400 <= status < 500 or status == 408:
        return SendResult(Outcome.UNKNOWN)
    if status in (401, 403, 429) and code != UNSUBSCRIBED:
        return SendResult(Outcome.ACCOUNT_PROBLEM)
    return SendResult(classify_error(code))


def delivery_error(settings: SmsSettings, sid: str) -> int | None:
    """
    The error code of a text that wasn't delivered, 0 if it was, or None if that isn't
    known. Delivery errors come after Twilio has accepted the text.
    """
    try:
        status, body = _request(settings, "GET", f"Messages/{sid}")
    except requests.RequestException as e:
        log.warning(f"Twilio: could not look up a text ({type(e).__name__}).")
        return None
    if status != 200:
        log.warning(f"Twilio: could not look up a text (HTTP {status}).")
        return None
    if body.get("status") == "delivered":
        return 0
    if body.get("status") in ("undelivered", "failed"):
        return body.get("error_code") or -1
    return None


def read_balance(settings: SmsSettings) -> int | None:
    """The account's balance in millionths of a dollar, or None if it can't be read."""
    try:
        status, body = _request(settings, "GET", "Balance")
    except requests.RequestException as e:
        log.warning(f"Twilio: could not read the balance ({type(e).__name__}).")
        return None
    if status != 200 or body.get("currency") != "USD":
        log.error(
            f"Twilio: could not read a balance in US dollars (HTTP {status}, "
            f"error {body.get('code')})."
        )
        return None
    try:
        return int(Decimal(str(body.get("balance"))) * MICROS)
    except (InvalidOperation, ValueError, OverflowError):
        log.error("Twilio: the balance is not a number.")
        return None
