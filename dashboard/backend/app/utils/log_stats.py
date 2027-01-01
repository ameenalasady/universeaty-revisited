# dashboard/backend/app/utils/log_stats.py
"""
What the main backend's log says about the last 24 hours.

The log is read once, and after that only what was added to it. When it is rotated (or the
dashboard starts), everything is read again, including as many of the older files as it
takes to cover the 24 hours.

Each pattern is matched from the start of the message, and only for the module that logs
it: the log also has the addresses that anyone on the internet requests from the API.
tests/test_backend_messages.py checks the patterns against what the backend really logs.
"""

import os
import re
import threading
import time
from collections import Counter, defaultdict, deque
from functools import lru_cache
from typing import NamedTuple

from app.utils.privacy import mask_phones

WINDOW_SECONDS = 24 * 60 * 60
HOUR = 60 * 60
CHUNK_SIZE = 1024 * 1024
# Python doesn't limit how long these lists get, and a log can be full of errors
MAX_PROBLEMS = 1000
MAX_PROBLEM_LENGTH = 300

# The LOG_FORMAT of the main backend:
#   %(asctime)s - %(levelname)s - %(name)s:%(lineno)d - %(threadName)s - %(message)s
# Names of threads can have spaces, like "Thread-7 (send_auth_email)".
LINE_RE = re.compile(
    r"(?P<hour>\d{4}-\d\d-\d\d \d\d):(?P<minute>\d\d):(?P<second>\d\d) - "
    r"(?P<level>[A-Z]+) - (?:[\w.]*\.)?(?P<module>\w+):\d+ - .+? - (?P<message>.*)"
)

API_MODULES = ("api", "__main__")  # the second one when it is started by dev.py
REQUEST_RE = re.compile(r"Request End: .* - Status: (\d{3}) - Duration: (-?[\d.]+)ms$")

CHECK_START = "Watch Checker: Running check cycle..."
NOTHING_TO_CHECK = "No pending course watch requests or tracked courses found."
CHECK_SUMMARY_RE = re.compile(
    r"Finished periodic check for watched courses: (\d+) of (\d+) groups fetched, "
    r"(\d+) failed, (\d+) skipped, (\d+) of (\d+) courses covered"
)
CHECK_END_RE = re.compile(r"Watch Checker: Finished check cycle\. \(Took ([\d.]+)s\)")

EMAIL_SENT_RE = re.compile(
    r"HTML Email successfully sent to \S+ with subject '(.*)' via (\S+)$"
)
CODE_SUBJECT = "Your Universeaty Access Code"
PRIMARY_RE = re.compile(
    r"(?:No daily quota left on|Sending emails through) (\S+) (?:for the email|as) "
)
# These two stop all emails through a provider for a while
PROVIDER_PAUSED_RE = re.compile(
    r"(?:SMTP circuit breaker OPEN for|The sending limit of) (\S+) .*"
    r"Pausing its sends for (\d+)s\."
)
PROVIDER_WORKS_RE = re.compile(r"SMTP circuit breaker for (\S+) reset")
# Logged for every email while a provider is paused, which is known already
PROVIDER_SKIPPED_RE = re.compile(r"SMTP circuit breaker for \S+ is open;")
# One of these ends every alert email that no provider took
ALERT_NOT_SENT_RE = re.compile(
    r"Notification worker: (?:send failed|sending limit reached|invalid email recipient)"
    r"|Email generation failed for requests"
)
GAVE_UP_RE = re.compile(r"Request \d+ exceeded max notify attempts")

WORKERS_STARTED_RE = re.compile(r"Started \d+ background email worker threads\.")
TEXTS_ON = "Text alerts are on."
TEXTS_OFF_RE = re.compile(r"Text alerts are off: (.*)")
BALANCE_RE = re.compile(
    r"Text alerts: Twilio balance \$(-?[\d.]+), \$([\d.]+) of \$([\d.]+) counted"
)
TEXTS_PAUSED_RE = re.compile(r"Text alerts are paused for (\d+) seconds")
TEXT_RESULT_RE = re.compile(
    r"(?:Text to (?P<alert>\*{3}\d\d) for requests .*|Code to (?P<code>\*{3}\d\d)): "
    r"(?P<outcome>[A-Z_]+)\."
)
TEXT_NOT_SENT_RE = re.compile(
    r"(?:Text not sent|Code not sent to (?P<code>\*{3}\d\d)): (?P<reason>.+)\."
)
NUMBER_REMOVED_RE = re.compile(r"(\*{3}\d\d) was removed from its watches: (.+)\.")


class Check(NamedTuple):
    """One seat check. Without any counts if it ended early, which `failed` tells."""

    at: float
    seconds: float
    failed: bool
    groups: int = 0
    groups_fetched: int = 0
    courses: int = 0
    courses_covered: int = 0

    @property
    def missed(self):
        """The share of courses that it didn't get seats for, from 0 to 1."""
        if self.failed:
            return 1.0
        return 1 - self.courses_covered / self.courses if self.courses else 0.0


class Email(NamedTuple):
    at: float
    provider: str
    is_code: bool


class Problem(NamedTuple):
    at: float
    text: str


class TextProblem(NamedTuple):
    at: float
    kind: str  # "alert", "code" or "removed"
    to: str | None
    reason: str


class Balance(NamedTuple):
    at: float
    amount: float
    spent: float
    budget: float


@lru_cache(maxsize=64)
def _hour_start(hour):
    # The backend logs local time, and runs on the same machine
    return time.mktime(time.strptime(hour, "%Y-%m-%d %H"))


class LogStats:
    """Everything known from the log. Lists have only the last 24 hours."""

    def __init__(self):
        self.first_at = None
        self.last_at = None
        # By the time the hour starts
        self.lines = Counter()
        self.statuses = defaultdict(Counter)
        self.durations = defaultdict(list)

        self.checks = deque()
        self.last_check = None
        self._check = None  # what is known about the one that is running

        self.emails = deque()
        self.email_problems = deque(maxlen=MAX_PROBLEMS)
        self.alerts_not_sent = deque()
        self.primary_provider = None
        self.provider_paused_until = {}

        self.started_at = None
        self.texts_on = None  # None if the log doesn't go back to the start
        self.texts_off_reason = None
        self.texts_paused_until = 0.0
        self.texts_active_at = None  # last sign that they are on
        self.text_problems = deque(maxlen=MAX_PROBLEMS)
        self.balance = None

    def add(self, line):
        match = LINE_RE.match(line)
        if not match:
            return  # part of a traceback
        hour, minute, second, level, module, message = match.groups()
        hour_start = _hour_start(hour)
        at = hour_start + int(minute) * 60 + int(second)
        self.first_at = self.first_at or at
        self.last_at = at
        self.lines[hour_start] += 1

        if module in API_MODULES:
            if request := REQUEST_RE.match(message):
                self.statuses[hour_start][request[1]] += 1
                self.durations[hour_start].append(float(request[2]))
        elif module == "timetable_client":
            self._add_client_message(at, message)
        elif module == "email_utils":
            self._add_email_message(at, level, message)
        elif module in ("sms_alerts", "twilio_api"):
            self._add_text_message(at, message)
        elif module == "logging_config" and message.startswith("Logging initialized"):
            self._start(at)

    def _start(self, at):
        """The backend was started again, which ends whatever it was doing."""
        self.started_at = at
        self._check = None
        self.provider_paused_until.clear()
        self.texts_on = self.texts_off_reason = None
        self.texts_paused_until = 0.0

    def _add_client_message(self, at, message):
        if message == CHECK_START:
            self._check = {"failed": True}
        elif message == NOTHING_TO_CHECK:
            self._check = {"failed": False}
        elif match := CHECK_SUMMARY_RE.match(message):
            fetched, groups, _, _, covered, courses = map(int, match.groups())
            self._check = {
                "failed": False,
                "groups": groups,
                "groups_fetched": fetched,
                "courses": courses,
                "courses_covered": covered,
            }
        elif match := CHECK_END_RE.match(message):
            if self._check is not None:
                self.last_check = Check(at, float(match[1]), **self._check)
                self.checks.append(self.last_check)
            self._check = None
        elif ALERT_NOT_SENT_RE.match(message):
            self.alerts_not_sent.append(at)
        elif GAVE_UP_RE.match(message):
            self._add_email_problem(at, message)
        elif WORKERS_STARTED_RE.match(message):
            self.texts_on = False  # the next message says so if they are on

    def _add_email_message(self, at, level, message):
        if match := EMAIL_SENT_RE.match(message):
            self.emails.append(Email(at, match[2], match[1] == CODE_SUBJECT))
            return
        if match := PROVIDER_PAUSED_RE.match(message):
            self.provider_paused_until[match[1]] = at + int(match[2])
        elif match := PROVIDER_WORKS_RE.match(message):
            self.provider_paused_until.pop(match[1], None)
        elif match := PRIMARY_RE.match(message):
            self.primary_provider = match[1]
        if level != "INFO" and not PROVIDER_SKIPPED_RE.match(message):
            self._add_email_problem(at, message)

    def _add_email_problem(self, at, message):
        text = mask_phones(message)[:MAX_PROBLEM_LENGTH]
        self.email_problems.append(Problem(at, text))

    def _add_text_message(self, at, message):
        if match := BALANCE_RE.match(message):
            self.balance = Balance(at, *map(float, match.groups()))
        elif message == TEXTS_ON:
            self.texts_on = True
        elif match := TEXTS_OFF_RE.match(message):
            self.texts_off_reason = match[1]
            return
        elif match := TEXTS_PAUSED_RE.match(message):
            self.texts_paused_until = at + int(match[1])
        elif match := TEXT_RESULT_RE.match(message):
            if match["outcome"] != "ACCEPTED":
                kind = "code" if match["code"] else "alert"
                to = match["code"] or match["alert"]
                self.text_problems.append(TextProblem(at, kind, to, match["outcome"]))
        elif match := TEXT_NOT_SENT_RE.match(message):
            # Anyone can enter a number that isn't on a watch, so that is no problem
            if match["reason"] != "NO_WATCHES":
                kind = "code" if message.startswith("Code") else "alert"
                self.text_problems.append(
                    TextProblem(at, kind, match["code"], match["reason"])
                )
        elif match := NUMBER_REMOVED_RE.match(message):
            self.text_problems.append(TextProblem(at, "removed", match[1], match[2]))
        self.texts_active_at = at

    def forget_before(self, start):
        for events in (
            self.checks,
            self.emails,
            self.email_problems,
            self.text_problems,
        ):
            while events and events[0].at < start:
                events.popleft()
        while self.alerts_not_sent and self.alerts_not_sent[0] < start:
            self.alerts_not_sent.popleft()
        for by_hour in (self.lines, self.statuses, self.durations):
            for hour in [hour for hour in by_hour if hour + HOUR <= start]:
                del by_hour[hour]

    def traffic(self):
        """Requests to the API and lines in the log."""
        statuses = sum(self.statuses.values(), Counter())
        durations = sorted(ms for hour in self.durations.values() for ms in hour)
        return {
            "requests": {
                "total": sum(statuses.values()),
                "statuses": statuses,
                "errors_4xx": sum(n for s, n in statuses.items() if s[0] == "4"),
                "errors_5xx": sum(n for s, n in statuses.items() if s[0] == "5"),
                "p95_ms": durations[int(len(durations) * 0.95)] if durations else None,
            },
            "lines_per_hour": [
                {"start": hour, "lines": self.lines[hour]}
                for hour in sorted(self.lines)
            ],
        }


def _first_time(path):
    """When a log file starts, or None if that can't be told."""
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if match := LINE_RE.match(line):
                    return _hour_start(match["hour"]) + int(match["minute"]) * 60
    except OSError:
        pass
    return None


class LogReader:
    """Keeps the LogStats of a log file up to date."""

    def __init__(self, path):
        self._path = path
        self._lock = threading.Lock()
        self._reset()

    def _reset(self):
        self._stats = LogStats()
        self._inode = None
        self._offset = 0

    def read(self, now=None):
        """
        Brings the statistics up to date and returns them. They change while the next
        request reads on, so they are only to be used inside use().
        """
        start = (now or time.time()) - WINDOW_SECONDS
        try:
            info = os.stat(self._path)
        except OSError:
            self._reset()
            return self._stats
        if info.st_ino != self._inode or info.st_size < self._offset:
            self._reset()
            self._inode = info.st_ino
            for path in reversed(self._older_files(start)):
                self._read_file(path, 0)
        self._offset = self._read_file(self._path, self._offset)
        self._stats.forget_before(start)
        return self._stats

    def use(self, func, now=None):
        """Calls func with up-to-date statistics that don't change meanwhile."""
        with self._lock:
            return func(self.read(now))

    def _older_files(self, start):
        """The rotated files needed to go back to `start`, newest first."""
        paths = []
        path, number = self._path, 0
        while (first := _first_time(path)) is None or first > start:
            number += 1
            path = f"{self._path}.{number}"
            if not os.path.exists(path):
                break
            paths.append(path)
        return paths

    def _read_file(self, path, offset):
        """Adds all complete lines after the offset, and returns where they end."""
        try:
            with open(path, "rb") as f:
                f.seek(offset)
                rest = b""
                while chunk := f.read(CHUNK_SIZE):
                    lines = (rest + chunk).split(b"\n")
                    rest = lines.pop()
                    for line in lines:
                        self._stats.add(line.decode("utf-8", errors="ignore"))
                return f.tell() - len(rest)
        except OSError:
            return offset
