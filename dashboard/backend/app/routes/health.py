# dashboard/backend/app/routes/health.py
import sqlite3
import time

from app.config import read_limits
from app.routes.logs import log_reader
from app.utils.cache import ttl_cache
from app.utils.database import connect
from app.utils.health import email, seat_checks, texts
from flask import Blueprint, jsonify

health_bp = Blueprint("health", __name__)


def _health(log, now):
    # Needs only the log, and matters most, so it is there even without the database
    result = {
        "seat_checks": seat_checks(log, now),
        "email": None,
        "texts": None,
        "error": None,
    }
    try:
        limits = read_limits()
        with connect() as conn:
            result["email"] = email(log, conn, limits, now)
            result["texts"] = texts(log, conn, limits, now)
    except sqlite3.Error as e:
        result["error"] = f"The database could not be read: {e}"
    return result


@ttl_cache(ttl_seconds=10)
def _health_payload():
    now = time.time()
    return log_reader.use(lambda log: _health(log, now), now)


@health_bp.route("/api/health", methods=["GET"])
def api_health():
    try:
        return jsonify(_health_payload())
    except Exception as e:
        return jsonify({"error": str(e)}), 500
