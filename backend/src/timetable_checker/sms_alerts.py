# src/timetable_checker/sms_alerts.py
"""
Optional text messages about open seats, paid from a fixed amount of Twilio credit.

Texts are an extra next to the email. A text is queued only after its email was accepted
and the watches were marked as notified: until then the alert may be tried again, and
each try would be another text to pay for. The queue has its own thread, so a slow or
failing text can't hold up an email. Nothing is ever sent twice; a text that fails, or
is still waiting when the backend stops, is dropped.
"""

import logging
import queue
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
from typing import Any

from . import twilio_api
from .phone_numbers import mask_number, normalize_canadian_number
from .sms_settings import MICROS, SmsSettings, load_sms_settings
from .sms_storage import (
    ALERT,
    CODE,
    OFF_BY_USER,
    OFF_STOPPED,
    OFF_UNDELIVERABLE,
    Balance,
    Phone,
    Refusal,
    SmsStorage,
)
from .twilio_api import Outcome, SendResult

log = logging.getLogger(__name__)

# One segment on a Canadian long code, per Twilio's guidelines for Canada
MAX_TEXT_LENGTH = 136

BALANCE_INTERVAL_SECONDS = 30 * 60
BALANCE_RETRY_SECONDS = 5 * 60
# Without a newer reading than this, nothing is sent
BALANCE_MAX_AGE_SECONDS = 24 * 60 * 60

# How long to stop after an answer that says every text would be refused, and after none
ACCOUNT_PAUSE_SECONDS = 15 * 60
NO_ANSWER_PAUSE_SECONDS = 60

# Seats are usually gone by then
MAX_QUEUE_SECONDS = 10 * 60

# Texts are turned off for a number after this many in a row that didn't arrive
MAX_FAILURES = 2

OFF = "off"
AVAILABLE = "available"
USED_UP = "used_up"
PAUSED = "paused"

_UNAVAILABLE = {
    OFF: "Text alerts are not available.",
    USED_UP: "Text alerts have run out. Email alerts continue.",
    PAUSED: "Text alerts are paused right now. Try again later.",
}
_REFUSED = {
    Refusal.USED_UP: _UNAVAILABLE[USED_UP],
    Refusal.TOTAL_LIMIT: "You've had all your text alerts. Email alerts continue.",
    Refusal.CODE_LIMIT: "Too many codes were requested. Try again tomorrow.",
}


class SmsError(Exception):
    """Something to tell the person, with an HTTP status."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def _plain(text: str) -> str:
    """Only characters that take one place in the GSM alphabet all texts are sent in."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^A-Za-z0-9 .,:;()/&'+#*-]", " ", ascii_text).split())


def build_alert_text(openings: list[dict[str, Any]]) -> str:
    """One segment that names as many sections as fit and counts the rest."""
    names = []
    last_course = None
    for opening in openings:
        course = _plain(opening["course_code"])
        section = _plain(opening["section_display"])
        name = section if course == last_course else f"{course} {section}"
        names.append((name, f" ({opening['open_seats']})"))
        last_course = course

    def text(shown: list[str]) -> str:
        more = len(names) - len(shown)
        listed = ", ".join(shown) + (f" and {more} more" if more else "")
        return f"Universeaty: seats open in {listed}. Register: mytimetable.mcmaster.ca"

    for count in range(len(names), 0, -1):
        message = text([name + seats for name, seats in names[:count]])
        if len(message) <= MAX_TEXT_LENGTH:
            return message
    name, seats = names[0]
    too_long = len(message) - MAX_TEXT_LENGTH
    return text([name[:-too_long].rstrip() + seats])


def build_code_text(code: str) -> str:
    return (
        f"Universeaty: {code} is your code to get seat alerts by text. "
        "It works for 10 minutes. Reply STOP to end texts."
    )


class SmsAlerts:
    """Does nothing at all unless Twilio is set up."""

    def __init__(self, db_path: str, settings: SmsSettings | None = None):
        if settings is None:
            settings, problems = load_sms_settings()
            if problems:
                log.error(f"Text alerts are off: {'; '.join(problems)}.")
        self._storage = None
        if settings:
            try:
                self._storage = SmsStorage(db_path)
            except sqlite3.Error:
                # Emails have to work without this
                log.exception("Text alerts are off: no access to the database.")
                settings = None
        self._settings = settings
        self._balance: Balance | None = None
        self._paused_until = 0.0
        self._queue: queue.Queue[tuple[str, list[dict[str, Any]], float] | None] = (
            queue.Queue()
        )
        self._thread: threading.Thread | None = None

    # --- Background thread ---

    def start(self):
        if self._settings:
            self._thread = threading.Thread(
                target=self._work, daemon=True, name="SmsWorker"
            )
            self._thread.start()
            log.info("Text alerts are on.")

    def stop(self):
        if self._thread:
            self._queue.put(None)
            self._thread.join(timeout=10)

    def alert(self, email: str, openings: list[dict[str, Any]]):
        """Queues a text about an alert that was emailed. Returns straight away."""
        if self._settings:
            self._queue.put((email.lower(), openings, time.time()))

    def _work(self):
        next_check = 0.0
        while True:
            try:
                if time.time() >= next_check:
                    next_check = time.time() + BALANCE_RETRY_SECONDS
                    if self.refresh_balance():
                        next_check = time.time() + BALANCE_INTERVAL_SECONDS
                    self._storage.clean_up()
                try:
                    task = self._queue.get(timeout=max(0.0, next_check - time.time()))
                except queue.Empty:
                    continue
                if task is None:
                    return
                self._send_alert(*task)
            except Exception:
                log.exception("Unexpected error in the text message worker.")

    def refresh_balance(self) -> bool:
        read_at = time.time()
        amount = twilio_api.read_balance(self._settings)
        if amount is None:
            return False
        self._balance = Balance(amount, read_at)
        log.info(
            f"Text alerts: Twilio balance ${amount / MICROS:.2f}, "
            f"${self._storage.spent() / MICROS:.2f} of "
            f"${self._settings.budget / MICROS:.2f} counted as spent."
        )
        return True

    # --- Sending ---

    def state(self) -> str:
        if not self._settings:
            return OFF
        now = time.time()
        balance = self._balance
        if (
            now < self._paused_until
            or not balance
            or now - balance.read_at > BALANCE_MAX_AGE_SECONDS
        ):
            return PAUSED
        if not self._storage.can_afford_text(self._settings, balance):
            return USED_UP
        return AVAILABLE

    def _reserve(self, kind: str, email: str, phone: str) -> int | Refusal:
        reservation = self._storage.reserve(
            kind, email, phone, self._settings, self._balance
        )
        if isinstance(reservation, Refusal):
            log.info(f"Text ({kind}) not sent: {reservation.name}.")
        return reservation

    def _send(self, reservation: int, kind: str, phone: str, text: str) -> SendResult:
        """Sends a text that has been reserved and corrects the record of it."""
        result = twilio_api.send_message(self._settings, phone, text)
        log.info(f"Text ({kind}) to {mask_number(phone)}: {result.outcome.name}.")

        if result.outcome is Outcome.ACCEPTED:
            if result.segments > 1:
                log.warning(f"A text ({kind}) took {result.segments} segments.")
                self._storage.settle(
                    reservation, result.segments * self._settings.cost_per_text
                )
        elif result.outcome is Outcome.UNKNOWN:
            # It may have been sent, so it stays paid for
            self._pause(NO_ANSWER_PAUSE_SECONDS)
        elif result.outcome is Outcome.ACCOUNT_PROBLEM:
            self._pause(ACCOUNT_PAUSE_SECONDS)
            self._storage.release(reservation)
        elif kind == CODE:
            # Free, but it still counts as a request for a code
            self._storage.settle(reservation, 0)
        else:
            self._storage.release(reservation)
        return result

    def _pause(self, seconds: int):
        self._paused_until = max(self._paused_until, time.time() + seconds)
        log.error(f"Text alerts are paused for {seconds} seconds after a failure.")

    def _send_alert(self, email: str, openings: list[dict[str, Any]], queued: float):
        phone = self._storage.phone(email)
        if not phone or not phone.enabled:
            return
        if time.time() - queued > MAX_QUEUE_SECONDS:
            log.warning("Text (alert) not sent: it waited too long.")
            return
        if (state := self.state()) != AVAILABLE:
            log.info(f"Text (alert) not sent: {state}.")
            return

        failures = phone.failures
        if phone.last_sid:
            failures = self._check_last_text(email, phone)
            if failures is None:
                return

        reservation = self._reserve(ALERT, email, phone.number)
        if isinstance(reservation, Refusal):
            return
        text = build_alert_text(openings)
        result = self._send(reservation, ALERT, phone.number, text)
        if result.outcome is Outcome.REJECTED:
            failures += 1
        if not self._turn_off_if_hopeless(email, result.outcome, failures):
            self._storage.record_delivery(email, failures, result.sid)

    def _check_last_text(self, email: str, phone: Phone) -> int | None:
        """
        Looks up what happened to the previous text, so that a number nothing arrives at
        isn't paid for again and again. Returns how many in a row have failed, or None if
        no text should be sent.
        """
        error = twilio_api.delivery_error(self._settings, phone.last_sid)
        if error is None:
            return phone.failures
        outcome = twilio_api.classify_error(error) if error else Outcome.ACCEPTED
        if outcome is Outcome.ACCOUNT_PROBLEM:
            self._storage.record_delivery(email, phone.failures, None)
            self._pause(ACCOUNT_PAUSE_SECONDS)
            return None
        failures = phone.failures + 1 if error else 0
        self._storage.record_delivery(email, failures, None)
        if self._turn_off_if_hopeless(email, outcome, failures):
            return None
        return failures

    def _turn_off_if_hopeless(
        self, email: str, outcome: Outcome, failures: int
    ) -> bool:
        if outcome is Outcome.UNSUBSCRIBED:
            reason = OFF_STOPPED
        elif outcome is Outcome.BAD_NUMBER or failures >= MAX_FAILURES:
            reason = OFF_UNDELIVERABLE
        else:
            return False
        self._storage.turn_off(email, reason)
        log.info(f"Texts turned off for one number: {reason}.")
        return True

    # --- The person's own settings ---

    def _require_setup(self):
        if not self._settings:
            raise SmsError(_UNAVAILABLE[OFF], 404)

    def status(self, email: str) -> dict[str, Any]:
        """What the Manage page shows. Never includes the whole number or the balance."""
        if not self._settings:
            return {"status": OFF}
        email = email.lower()
        phone = self._storage.phone(email)
        unconfirmed = self._storage.unconfirmed_number(email)
        sent = self._storage.alerts_sent(email)
        return {
            "status": self.state(),
            "phone": phone
            and {
                "last_digits": phone.number[-4:],
                "enabled": phone.enabled,
                "off_reason": phone.off_reason,
            },
            "code_sent_to": unconfirmed and unconfirmed[-4:],
            "daily_limit": self._settings.daily_limit,
            "total_limit": self._settings.total_limit,
            "texts_left": max(0, self._settings.total_limit - sent),
        }

    def request_code(self, email: str, raw_number: object):
        self._require_setup()
        email = email.lower()
        number = normalize_canadian_number(raw_number)
        if not number:
            raise SmsError(
                "Enter a Canadian mobile number with its area code, like 905 555 0123.",
                400,
            )
        current = self._storage.phone(email)
        if current and current.number == number:
            raise SmsError("This number is already confirmed.", 409)
        if (state := self.state()) != AVAILABLE:
            raise SmsError(_UNAVAILABLE[state], 503)

        reservation = self._reserve(CODE, email, number)
        if isinstance(reservation, Refusal):
            raise SmsError(
                _REFUSED[reservation], 503 if reservation is Refusal.USED_UP else 429
            )
        code = f"{secrets.randbelow(10**6):06d}"
        self._storage.save_code(email, number, code)
        result = self._send(reservation, CODE, number, build_code_text(code))
        # After UNKNOWN the code may still arrive, so it stays usable
        if result.outcome in (Outcome.ACCEPTED, Outcome.UNKNOWN):
            return
        self._storage.delete_code(email)
        if result.outcome is Outcome.ACCOUNT_PROBLEM:
            raise SmsError(_UNAVAILABLE[PAUSED], 503)
        if result.outcome is Outcome.UNSUBSCRIBED:
            raise SmsError(
                "This number replied STOP to our texts. Reply START to the last one, "
                "then try again.",
                409,
            )
        raise SmsError("This number can't get our texts. Try another one.", 400)

    def confirm(self, email: str, code: object):
        self._require_setup()
        digits = re.sub(r"[\s-]", "", code) if isinstance(code, str) else ""
        if not re.fullmatch(r"[0-9]{6}", digits):
            raise SmsError("Enter the 6-digit code from the text.", 400)
        confirmed = self._storage.confirm_code(email.lower(), digits)
        if confirmed is None:
            raise SmsError("This code no longer works. Ask for a new one.", 410)
        if not confirmed:
            raise SmsError("That code isn't right. Check the text and try again.", 400)

    def set_enabled(self, email: str, enabled: bool):
        self._require_setup()
        email = email.lower()
        if not (
            self._storage.turn_on(email)
            if enabled
            else self._storage.turn_off(email, OFF_BY_USER)
        ):
            raise SmsError("You haven't added a phone number.", 404)

    def remove(self, email: str):
        self._require_setup()
        self._storage.remove(email.lower())
