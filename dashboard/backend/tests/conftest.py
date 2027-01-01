"""
A made-up database and log for every test. The database is made by the main backend's own
storage classes, so the tests notice when its tables change.
"""

import logging
import os
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

DASHBOARD = Path(__file__).parents[1]
MAIN_BACKEND = DASHBOARD.parents[1] / "backend"
sys.path[:0] = [str(DASHBOARD), str(MAIN_BACKEND)]

# Nothing real is read: no .env, database or log, and no API
for name in ("DATABASE_PATH", "LOG_FILE_PATH", "LIMITS_PATH"):
    os.environ[f"DASHBOARD_{name}"] = os.devnull
os.environ["DASHBOARD_API_URL"] = "http://127.0.0.1:9"

# The backend sets up its log file when it is imported, unless there is a handler already
_handler = logging.NullHandler()
logging.getLogger().addHandler(_handler)
# The package file of the backend's tests imports it without network, .env or threads
from tests.alert_helpers import old_phone_watch  # noqa: E402, I001
from timetable_checker.request_storage import RequestStorage  # noqa: E402

logging.getLogger().removeHandler(_handler)

from app import main  # noqa: E402
from app.routes import database, health, logs  # noqa: E402
from app.utils import database as database_utils  # noqa: E402
from app.utils import terms  # noqa: E402
from app.utils.log_stats import LogReader  # noqa: E402

FALL, WINTER = "3202630", "3202710"  # finished and not, on the day of the tests
PHONE, OTHER_PHONE = "+14165550123", "+19055550199"
TODAY = datetime(2027, 1, 15, 18, tzinfo=UTC)


def pytest_report_header():
    return f"sqlite: {sqlite3.sqlite_version}"  # production has 3.34.1


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch, tmp_path):
    monkeypatch.setattr(terms.backend_terms, "_now", lambda: TODAY)
    monkeypatch.setattr(terms, "_names", {})
    monkeypatch.setattr(terms, "_next_refresh", 0.0)
    monkeypatch.setattr(database_utils, "DATABASE_PATH", str(tmp_path / "watches.db"))
    reader = LogReader(str(tmp_path / "app.log"))
    monkeypatch.setattr(logs, "log_reader", reader)
    monkeypatch.setattr(health, "log_reader", reader)
    monkeypatch.setattr(logs, "LOG_FILE_PATH", str(tmp_path / "app.log"))


@pytest.fixture
def db(tmp_path):
    """The database, with shortcuts to add watches and to change anything."""
    path = str(tmp_path / "watches.db")
    storage = RequestStorage(path)

    def watch(email=None, phone=None, course="MATH 1ZA3", term=WINTER, section="C01"):
        if not email:  # from an earlier version of the main backend
            return old_phone_watch(path, phone, course, section, term)
        _, request_id = storage.add_or_update_request(
            email, term, course, f"{course}-{section}", f"LEC {section}", phone
        )
        return request_id

    def execute(sql, *params):
        conn = sqlite3.connect(path)
        with conn:
            conn.execute(sql, params)
        conn.close()

    return SimpleNamespace(path=path, storage=storage, watch=watch, execute=execute)


@pytest.fixture
def log(tmp_path):
    """Adds lines to the log, as the main backend formats them."""
    path = tmp_path / "app.log"
    path.touch()

    def write(message, module="timetable_client", ago=0, level="INFO", thread="Main"):
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - ago))
        with path.open("a") as f:
            f.write(f"{at} - {level} - timetable_checker.{module}:1 - {thread} - ")
            f.write(f"{message}\n")

    write.path = path
    return write


@pytest.fixture
def get():
    """Gets a path of the dashboard's API, without anything cached."""
    client = main.app.test_client()

    def _get(path, status=200):
        for cached in (
            database._snapshot_stats,
            database._overview_payload,
            database._top_payload,
            health._health_payload,
            logs._stats_payload,
        ):
            cached.clear()
        response = client.get(path)
        assert response.status_code == status, response.text
        return response.json

    return _get
