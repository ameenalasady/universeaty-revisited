# src/timetable_checker/config.py
import logging
import os
import re
from dataclasses import dataclass, field

from dotenv import load_dotenv

log = logging.getLogger(__name__)  # Use logger for messages here too

# --- Path Calculation (Done Once) ---
# Determine the project root directory (backend/) based on this file's location
CONFIG_DIR = os.path.dirname(os.path.abspath(__file__))  # src/timetable_checker/
SRC_DIR = os.path.dirname(CONFIG_DIR)  # src/
PROJECT_ROOT = os.path.dirname(SRC_DIR)  # backend/

# --- Load .env File (Done Once) ---
ENV_PATH = os.path.join(PROJECT_ROOT, ".env")
try:
    loaded = load_dotenv(dotenv_path=ENV_PATH)
    if loaded:
        log.info(f"Loaded environment variables from: {ENV_PATH}")
    else:
        log.warning(f".env file not found or empty at: {ENV_PATH}")
except Exception as e:
    log.error(f"Error loading .env file from {ENV_PATH}: {e}")


# --- Define Configuration Constants ---

# Paths
LOG_DIRECTORY = os.path.join(PROJECT_ROOT, "logs")
LOG_FILENAME = "timetable_checker.log"
LOG_FILE_PATH = os.path.join(LOG_DIRECTORY, LOG_FILENAME)
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
DATABASE_FILENAME = "course_watches.db"
DATABASE_PATH = os.path.join(DATA_DIR, DATABASE_FILENAME)
TEMPLATE_DIR = os.path.join(CONFIG_DIR, "templates")  # src/timetable_checker/templates/

# Logging Settings
LOG_LEVEL_STR = os.environ.get("LOG_LEVEL", "INFO").upper()
LOG_LEVEL = getattr(
    logging, LOG_LEVEL_STR, logging.INFO
)  # Default to INFO if invalid level in .env
LOG_FORMAT = (
    "%(asctime)s - %(levelname)s - %(name)s:%(lineno)d - %(threadName)s - %(message)s"
)
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
# Allow overriding rotation settings via .env if desired, otherwise use defaults
MAX_LOG_SIZE_BYTES = (
    int(os.environ.get("MAX_LOG_SIZE_MB", 10)) * 1024 * 1024
)  # Default 10 MB
BACKUP_COUNT = int(os.environ.get("LOG_BACKUP_COUNT", 5))  # Default 5 backups

# Email Settings
EMAIL_SENDER = os.environ.get("EMAIL_SENDER")
EMAIL_PASSWORD = os.environ.get("PASSWORD")  # Ensure this key matches your .env file

# What is wrong with the optional settings below. email_utils logs these, because
# logging isn't set up yet while this file is loading.
EMAIL_CONFIG_PROBLEMS: list[str] = []


def _looks_like_email(value: str) -> bool:
    return re.fullmatch(r"[^@\s<>,]+@[^@\s<>,]+\.[^@\s<>,]+", value) is not None


# Optional Reply-To address for all emails, whichever provider sends them
EMAIL_REPLY_TO = os.environ.get("EMAIL_REPLY_TO", "").strip()
if EMAIL_REPLY_TO and not _looks_like_email(EMAIL_REPLY_TO):
    EMAIL_CONFIG_PROBLEMS.append(
        "EMAIL_REPLY_TO is not a plain email address, so it is ignored."
    )
    EMAIL_REPLY_TO = ""


@dataclass(frozen=True)
class SmtpSettings:
    """An SMTP provider to use before the Gmail account."""

    host: str
    port: int  # 465 uses TLS from the start, any other port STARTTLS
    username: str
    password: str = field(repr=False)
    sender: str
    daily_limit: int  # Most emails to send through it per UTC day
    auth_reserve: int  # Part of the daily limit that only access codes may use


def _read_smtp_provider(which: str) -> SmtpSettings | None:
    """
    Reads for example PRIMARY_SMTP_*, if `which` is "primary". Returns None if it isn't
    set, or is set but can't be used, which is then added to EMAIL_CONFIG_PROBLEMS.
    """
    prefix = f"{which.upper()}_SMTP_"
    problems: list[str] = []

    def text(name: str) -> str:
        value = os.environ.get(prefix + name, "").strip()
        if not value:
            problems.append(f"{prefix}{name} is missing")
        return value

    def whole_number(name: str, default: int, minimum: int) -> int:
        value = os.environ.get(prefix + name, "").strip()
        if not value:
            return default
        if value.isdecimal() and int(value) >= minimum:
            return int(value)
        problems.append(f"{prefix}{name} is not a whole number of at least {minimum}")
        return default

    settings = SmtpSettings(
        host=text("HOST"),
        port=whole_number("PORT", 587, 1),
        username=text("USERNAME"),
        password=text("PASSWORD"),
        sender=text("SENDER"),
        daily_limit=whole_number("DAILY_LIMIT", 100, 1),
        auth_reserve=whole_number("AUTH_RESERVE", 20, 0),
    )
    if settings.sender and not _looks_like_email(settings.sender):
        problems.append(f"{prefix}SENDER is not a plain email address")
    if settings.auth_reserve >= settings.daily_limit:
        problems.append(f"{prefix}AUTH_RESERVE is not below {prefix}DAILY_LIMIT")

    if not problems:
        return settings
    if any(
        value.strip() for name, value in os.environ.items() if name.startswith(prefix)
    ):
        EMAIL_CONFIG_PROBLEMS.append(
            f"The {which} SMTP provider is not set up correctly, so no emails go "
            f"through it: {'; '.join(problems)}."
        )
    return None


def _read_smtp_providers() -> list[SmtpSettings]:
    """
    Returns the optional SMTP providers (e.g. Resend, then Amazon SES) in the order to
    try them. The Gmail account above comes after them. See backend/EMAIL_SETUP.md.
    """
    primary = _read_smtp_provider("primary")
    secondary = _read_smtp_provider("secondary")
    if primary and secondary and primary.host.lower() == secondary.host.lower():
        # The emails of a day are counted by host, so they would share one count
        EMAIL_CONFIG_PROBLEMS.append(
            "SECONDARY_SMTP_HOST is the same as PRIMARY_SMTP_HOST, so no emails go "
            "through the secondary SMTP provider."
        )
        secondary = None
    return [settings for settings in (primary, secondary) if settings]


SMTP_PROVIDERS = _read_smtp_providers()

# API / Service Settings
ADMIN_API_KEY = os.environ.get("ADMIN_API_KEY")
BASE_URL_MYTIMETABLE = "https://mytimetable.mcmaster.ca"

# Auth Settings
JWT_SECRET_KEY = os.environ.get("JWT_SECRET_KEY", "dev-secret-key-do-not-use-in-prod")
AUTH_TOKEN_EXPIRY_MINUTES = int(os.environ.get("AUTH_TOKEN_EXPIRY_MINUTES", 15))
JWT_EXPIRY_HOURS = int(os.environ.get("JWT_EXPIRY_HOURS", 24))

# Client Timing Defaults
DEFAULT_CHECK_INTERVAL_SECONDS = int(
    os.environ.get("DEFAULT_CHECK_INTERVAL_SECONDS", 15)
)  # Default 15 seconds
DEFAULT_UPDATE_INTERVAL_SECONDS = int(
    os.environ.get("DEFAULT_UPDATE_INTERVAL_SECONDS", 3600)
)  # Default 1 hour
FETCH_DETAILS_TIMEOUT_SECONDS = int(
    os.environ.get("FETCH_DETAILS_TIMEOUT_SECONDS", 10)
)  # Timeout for fetching one group of courses
# How many courses the seat check asks MyTimetable for in one request. The response
# time grows with the number of courses: about 3 s for 40, but 17 s for 200.
FETCH_DETAILS_GROUP_SIZE = max(1, int(os.environ.get("FETCH_DETAILS_GROUP_SIZE", 40)))

# --- Email Notification Safety Settings ---
# Number of background workers that send notification emails concurrently.
EMAIL_WORKER_THREADS = int(os.environ.get("EMAIL_WORKER_THREADS", 4))

# Shared rate limit applied across ALL workers combined (not per-worker), to keep
# outbound SMTP traffic to Gmail at a steady, non-bursty pace regardless of queue depth.
EMAIL_RATE_PER_MINUTE = int(os.environ.get("EMAIL_RATE_PER_MINUTE", 24))

# Circuit breaker: after this many consecutive SMTP failures, stop attempting sends
# entirely for the cooldown period. Last-resort safety net; the rate limiter above
# is the primary defense against Gmail throttling.
SMTP_CIRCUIT_FAILURE_THRESHOLD = int(
    os.environ.get("SMTP_CIRCUIT_FAILURE_THRESHOLD", 5)
)
SMTP_CIRCUIT_COOLDOWN_SECONDS = int(
    os.environ.get("SMTP_CIRCUIT_COOLDOWN_SECONDS", 180)
)  # 3 minutes

# Per-request exponential backoff, so a single stuck request doesn't get retried
# every check cycle. base * 2^fail_count, capped at max.
NOTIFY_BACKOFF_BASE_SECONDS = int(os.environ.get("NOTIFY_BACKOFF_BASE_SECONDS", 30))
NOTIFY_BACKOFF_MAX_SECONDS = int(os.environ.get("NOTIFY_BACKOFF_MAX_SECONDS", 600))
NOTIFY_MAX_ATTEMPTS = int(os.environ.get("NOTIFY_MAX_ATTEMPTS", 15))

# Gmail's personal-account SMTP sending limit is roughly 500 recipients/24h
# (vs. 2000/day for Google Workspace). We don't currently enforce this, just
# warn loudly in logs as we approach it so it's visible before we get hard-rejected.
EMAIL_DAILY_WARN_THRESHOLDS = [
    int(x) for x in os.environ.get("EMAIL_DAILY_WARN_THRESHOLDS", "400,480").split(",")
]

# External Links (Used in Templates/Emails)
MYTIMETABLE_URL = "https://mytimetable.mcmaster.ca"
UNIVERSEATY_URL = os.environ.get(
    "UNIVERSEATY_URL", "https://universeaty.ca"
)  # Allow override via .env
# Public address of this API, for the one-click unsubscribe header in seat alerts.
# Only the live site has a default; anywhere else the header is left out until it is set.
PUBLIC_API_URL = os.environ.get(
    "PUBLIC_API_URL",
    "https://api.universeaty.ca"
    if UNIVERSEATY_URL.rstrip("/") == "https://universeaty.ca"
    else "",
)
SUPPORT_LINK = os.environ.get("SUPPORT_LINK", "https://ko-fi.com/ameenalasady")

# Input Validation Limits
MAX_EMAIL_LENGTH = 254  # Standard email length limit
MAX_TERM_ID_LENGTH = 10  # Should be short (e.g., "3202510")
MAX_COURSE_CODE_LENGTH = 50  # Generous limit for course codes
MAX_SECTION_KEY_LENGTH = 100  # Generous limit for section keys

# --- Log Confirmation ---
# Verify critical variables (optional but helpful for debugging)
if not EMAIL_SENDER:
    log.warning("Config: EMAIL_SENDER environment variable not set.")
if not EMAIL_PASSWORD:
    log.warning(
        "Config: EMAIL_PASSWORD environment variable not set. Email notifications will fail."
    )
if not ADMIN_API_KEY:
    log.warning(
        "Config: ADMIN_API_KEY environment variable not set. Protected endpoints may be inaccessible."
    )
if JWT_SECRET_KEY == "dev-secret-key-do-not-use-in-prod":
    log.warning(
        "Config: JWT_SECRET_KEY is using the default development value. PLEASE CHANGE THIS IN PRODUCTION!"
    )

log.debug(
    f"Configuration loading complete. Log Level set to: {logging.getLevelName(LOG_LEVEL)}"
)
