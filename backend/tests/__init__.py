"""
Importing timetable_checker loads .env, opens the database and starts fetching from
MyTimetable. pytest loads this file before any test, so the first import happens here
with all of that cut off.
"""

import os
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime
from unittest.mock import patch

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
)
os.environ.setdefault("JWT_SECRET_KEY", "test-secret")
os.environ.setdefault("ADMIN_API_KEY", "test-admin-key")
for name in [
    name for name in os.environ if name.startswith(("TWILIO_", "SMS_", "VAPID_"))
]:
    del os.environ[name]

_connect = sqlite3.connect
_import_db = os.path.join(tempfile.mkdtemp(), "import.db")
with (
    patch("dotenv.load_dotenv", return_value=False),
    patch("requests.Session.request", side_effect=ConnectionError("no network")),
    patch("sqlite3.connect", lambda _path, **kw: _connect(_import_db, **kw)),
):
    from timetable_checker import api, terms, twilio_api

if api.client:
    api.client.shutdown_event.set()  # ends its background checks

twilio_api.API_URL = "http://127.0.0.1:9"  # nothing listens there; never the real one

# The terms in the tests aren't finished on this day, whenever the tests are run
terms._now = lambda: datetime(2026, 12, 1, tzinfo=UTC)
