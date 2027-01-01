# src/timetable_checker/sms_alerts.py
"""
Optional text messages about open seats, paid from a fixed amount of Twilio credit. The
same credit pays for the codes that people sign in to the Manage page with.

If a watch also has an email address, its text is an extra. It is queued only after the
email was accepted and the watch was marked as notified: until then the alert may be
tried again, and each try would be another text to pay for. If a watch has only a number,
the text is the alert, and the watch stays pending until the text can be sent.

Texts have their own thread, so a slow or failing one can't hold up an email. Nothing is
ever sent twice.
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
from .config import AUTH_TOKEN_EXPIRY_MINUTES
from .phone_numbers import mask_number
from .request_storage import RequestStorage
from .sms_settings import MICROS, SmsSettings, load_sms_settings
from .sms_storage import ALERT, CODE, Balance, Refusal, SmsStorage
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

# So that the answer to a request for a code can't be slowed down by sending it
CODE_DELAY_SECONDS = 0.5

# A number is removed after this many texts in a row that didn't arrive
MAX_FAILURES = 2


def _plain(text: str) -> str:
    """Only characters that take one place in the GSM alphabet all texts are sent in."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^A-Za-z0-9 .,:;()/&'+#*-]", " ", ascii_text).split())


def build_alert_text(openings: list[dict[str, Any]]) -> str:
    """One segment that names as many sections as fit and counts the rest."""
    names = []
    last_course = None
    # A number can be on two watches of the same section, one of them with an email
    sections = {(o["term_id"], o["section_key"]): o for o in openings}
    for opening in sorted(sections.values(), key=lambda o: o["course_code"]):
        course = _plain(opening["course_code"])
        section = _plain(opening["section_display"])
        name = section if course == last_course else f"{course} {section}"
        names.append((name, f" ({opening['open_seats']})"))
        last_course = course

    def text(shown: list[str]) -> str:
        more = len(names) - len(shown)
        listed = ", ".join(shown) + (f" and {more} more" if more else "")
        return (
            f"Universeaty: seats open in {listed}. "
            "Register: mytimetable.mcmaster.ca Reply STOP to end."
        )

    for count in range(len(names), 0, -1):
        message = text([name + seats for name, seats in names[:count]])
        if len(message) <= MAX_TEXT_LENGTH:
            return message
    name, seats = names[0]
    too_long = len(message) - MAX_TEXT_LENGTH
    return text([name[:-too_long].rstrip() + seats])


def build_code_text(code: str) -> str:
    return (
        f"Universeaty: {code} is your code to manage your watches. It works for "
        f"{AUTH_TOKEN_EXPIRY_MINUTES} minutes. If you didn't ask for it, ignore this text."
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

    def alert(self, phone: str, openings: list[dict[str, Any]]):
        """Queues a text about all of these openings. Returns straight away."""
        if self._settings:
            self._queue.put((phone, openings, time.time()))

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

    # --- Whether texts can be sent ---

    def refusal(self, phone: str | None = None, kind: str = ALERT) -> Refusal | None:
        """Why no text can be sent now, to this number or, without one, to anybody."""
        if not self._settings:
            return Refusal.OFF
        now = time.time()
        balance = self._balance
        if (
            now < self._paused_until
            or not balance
            or now - balance.read_at > BALANCE_MAX_AGE_SECONDS
        ):
            return Refusal.PAUSED
        return self._storage.refusal(phone, self._settings, balance, kind)

    def can_send_codes(self) -> bool:
        """Whether people can sign in by phone now. The same for every number."""
        return self.refusal(kind=CODE) is None

    @property
    def watch_limit(self) -> int:
        """How many pending watches can have the same number."""
        return self._settings.watch_limit if self._settings else 0

    def must_wait(self, phone: str) -> bool:
        """
        Whether an alert that is only a text has to wait for now. Checked every cycle
        while a seat is open, so it doesn't contact Twilio or write to the log.
        """
        return self.refusal(phone) not in (None, Refusal.TOTAL_LIMIT)

    def problem(self, phone: str) -> str | None:
        """Why a new watch can't have this number, in words for the person."""
        refusal = self.refusal(phone)
        if refusal is Refusal.TOTAL_LIMIT:
            return "This number has had all its texts."
        if refusal in (None, Refusal.DAILY_LIMIT, Refusal.DAILY_LIMIT_ALL):
            return None  # may well be over when a seat opens
        return "Texts are not available right now."

    # --- Sending ---

    def _pause(self, seconds: int):
        self._paused_until = max(self._paused_until, time.time() + seconds)
        log.error(f"Text alerts are paused for {seconds} seconds after a failure.")

    def _send_alert(self, phone: str, openings: list[dict[str, Any]], queued: float):
        # The person may have stopped texts, or been sent this one, since it was queued
        wanted = self._storage.still_wanted(phone, [o["request_id"] for o in openings])
        openings = [o for o in openings if o["request_id"] in wanted]
        if not openings:
            return
        if time.time() - queued > MAX_QUEUE_SECONDS:
            log.warning("Text not sent: it waited too long.")
            return
        refusal = self.refusal(phone)
        if refusal is Refusal.TOTAL_LIMIT:
            self._remove(phone, RequestStorage.STATUS_ERROR, "it had all its texts")
            return
        if refusal:
            log.info(f"Text not sent: {refusal.name}.")
            return
        failures = self._check_last_text(phone)
        if failures is None:
            return

        text_only_ids = [request_id for request_id, only in wanted.items() if only]
        reservation = self._storage.reserve(
            phone, text_only_ids, self._settings, self._balance
        )
        if isinstance(reservation, Refusal):
            log.info(f"Text not sent: {reservation.name}.")
            return

        result = self._send(
            phone,
            build_alert_text(openings),
            reservation,
            f"Text to {mask_number(phone)} for requests {sorted(wanted)}",
        )
        if result.outcome not in (Outcome.ACCEPTED, Outcome.UNKNOWN):
            rejected = result.outcome is Outcome.REJECTED
            self._storage.release(reservation, text_only_ids, failed=rejected)
            failures += rejected
        if not self._remove_if_hopeless(phone, result.outcome, failures):
            self._storage.record_delivery(phone, failures, result.sid)

    def _send(
        self, phone: str, text: str, reservation: int, description: str
    ) -> SendResult:
        """Sends a text that is reserved. The caller deals with one that wasn't sent."""
        result = twilio_api.send_message(self._settings, phone, text)
        log.info(f"{description}: {result.outcome.name}.")
        if result.outcome is Outcome.ACCEPTED and result.segments > 1:
            log.warning(f"A text took {result.segments} segments.")
            self._storage.settle(
                reservation, result.segments * self._settings.cost_per_text
            )
        elif result.outcome is Outcome.UNKNOWN:
            # It may have been sent, so it stays paid for and isn't repeated
            self._pause(NO_ANSWER_PAUSE_SECONDS)
        elif result.outcome is Outcome.ACCOUNT_PROBLEM:
            self._pause(ACCOUNT_PAUSE_SECONDS)
        return result

    def send_code(self, phone: str):
        """
        Texts a code to sign in with, if the number is on a watch and the limits allow
        it. Returns straight away and doesn't tell, as anyone can enter any number.
        """
        timer = threading.Timer(CODE_DELAY_SECONDS, self._send_code, [phone])
        timer.name = "SmsCode"
        timer.daemon = True
        timer.start()

    def _send_code(self, phone: str):
        try:
            # It can have changed since the request
            if not self.can_send_codes():
                return
            code = f"{secrets.randbelow(10**6):06}"
            reservation = self._storage.reserve_code(
                phone, code, self._settings, self._balance
            )
            if isinstance(reservation, Refusal):
                log.info(f"Code not sent to {mask_number(phone)}: {reservation.name}.")
                return
            result = self._send(
                phone,
                build_code_text(code),
                reservation,
                f"Code to {mask_number(phone)}",
            )
            if result.outcome not in (Outcome.ACCEPTED, Outcome.UNKNOWN):
                # Costs nothing, but counts as one of today's codes. Otherwise Twilio
                # could be asked again and again for a number that replied STOP.
                self._storage.settle(reservation, 0)
            # Whether codes arrive isn't looked up. A stranger can ask for them while the
            # phone is off, and that must not end anybody's watches.
            self._remove_if_hopeless(phone, result.outcome, failures=0)
        except Exception:
            log.exception("Unexpected error while sending a sign-in code.")

    def _check_last_text(self, phone: str) -> int | None:
        """
        Looks up what happened to the previous text, so that a number nothing arrives at
        isn't paid for again and again. Returns how many in a row have failed, or None if
        no text should be sent.
        """
        failures, last_sid = self._storage.last_text(phone)
        error = last_sid and twilio_api.delivery_error(self._settings, last_sid)
        if error is None:
            return failures
        outcome = twilio_api.classify_error(error) if error else Outcome.ACCEPTED
        if outcome is Outcome.ACCOUNT_PROBLEM:
            self._storage.record_delivery(phone, failures, None)
            self._pause(ACCOUNT_PAUSE_SECONDS)
            return None
        failures = failures + 1 if error else 0
        if self._remove_if_hopeless(phone, outcome, failures):
            return None
        self._storage.record_delivery(phone, failures, None)
        return failures

    def _remove_if_hopeless(self, phone: str, outcome: Outcome, failures: int) -> bool:
        if outcome is Outcome.UNSUBSCRIBED:
            self._remove(phone, RequestStorage.STATUS_CANCELLED, "it replied STOP")
        elif outcome is Outcome.BAD_NUMBER or failures >= MAX_FAILURES:
            self._remove(phone, RequestStorage.STATUS_ERROR, "texts don't arrive")
        else:
            return False
        return True

    def _remove(self, phone: str, status: str, reason: str):
        self._storage.remove_number(phone, status)
        log.info(f"{mask_number(phone)} was removed from its watches: {reason}.")
