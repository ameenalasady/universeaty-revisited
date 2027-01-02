# dashboard/backend/app/config.py
import os
from decimal import Decimal, InvalidOperation

# Traverse up 4 levels from dashboard/backend/app/config.py to reach universeaty-revisited root
APP_DIR = os.path.dirname(os.path.abspath(__file__))  # dashboard/backend/app
BACKEND_DIR = os.path.dirname(APP_DIR)  # dashboard/backend
DASHBOARD_ROOT = os.path.dirname(BACKEND_DIR)  # dashboard
PROJECT_ROOT = os.path.dirname(DASHBOARD_ROOT)  # universeaty-revisited root
MAIN_BACKEND_DIR = os.path.join(PROJECT_ROOT, "backend")

# Resolve paths to core production server outputs
DATABASE_PATH = os.environ.get(
    "DASHBOARD_DATABASE_PATH",
    os.path.join(MAIN_BACKEND_DIR, "data", "course_watches.db"),
)
LOG_FILE_PATH = os.environ.get(
    "DASHBOARD_LOG_FILE_PATH",
    os.path.join(MAIN_BACKEND_DIR, "logs", "timetable_checker.log"),
)
# Where the main backend's limits are set. See read_limits().
LIMITS_PATH = os.environ.get(
    "DASHBOARD_LIMITS_PATH", os.path.join(MAIN_BACKEND_DIR, ".env")
)
# The main API, which is only asked for the names of the terms
API_URL = os.environ.get("DASHBOARD_API_URL", "http://127.0.0.1:5000")

# The backend's rule for when a term is over, from its name
TERMS_MODULE_PATH = os.path.join(
    MAIN_BACKEND_DIR, "src", "timetable_checker", "terms.py"
)

# Static directory for serving React files
STATIC_DIR = os.path.join(BACKEND_DIR, "static")

# Settings of the main backend that the dashboard knows, with the backend's defaults
# (email: config.py, texts: sms_settings.py). None of them is a secret.
LIMIT_DEFAULTS = {
    "PRIMARY_SMTP_DAILY_LIMIT": Decimal(100),
    "PRIMARY_SMTP_AUTH_RESERVE": Decimal(20),
    "SECONDARY_SMTP_DAILY_LIMIT": Decimal(100),
    "SECONDARY_SMTP_AUTH_RESERVE": Decimal(20),
    "SMS_BUDGET_DOLLARS": Decimal(12),
    "SMS_COST_DOLLARS": Decimal("0.02"),
    "SMS_MIN_BALANCE_DOLLARS": Decimal(1),
    "SMS_DAILY_LIMIT_ALL": Decimal(100),
}
# The providers that emails go through before Gmail, in order. Not secret either.
HOST_NAMES = ("PRIMARY_SMTP_HOST", "SECONDARY_SMTP_HOST")


def read_limits(path=None):
    """
    The limits and hosts above as set in the main backend's .env, without the hosts that
    aren't set. That file has secrets too, so a line is only looked at if it starts with
    one of these names, and nothing else is kept.
    """
    limits = dict(LIMIT_DEFAULTS)
    try:
        with open(path or LIMITS_PATH, encoding="utf-8", errors="ignore") as f:
            for line in f:
                name, _, value = line.removeprefix("export ").partition("=")
                name = name.strip()
                if name not in LIMIT_DEFAULTS and name not in HOST_NAMES:
                    continue
                value = value.split("#")[0].strip().strip("'\"")
                if name in HOST_NAMES:
                    if value:
                        limits[name] = value
                    continue
                try:
                    amount = Decimal(value)
                except InvalidOperation:
                    continue
                if amount.is_finite() and amount >= 0:
                    limits[name] = amount
    except OSError:
        pass
    return limits
