# dashboard/backend/app/utils/terms.py
"""
Names of terms, and whether they are over.

The database has only term IDs. The names come from the main API and are remembered, so
they are still known while it is down. Whether a term is over is decided by the main
backend's own rule, which needs nothing but the name.
"""

import importlib.util
import json
import re
import threading
import time
import urllib.request

from app.config import API_URL, TERMS_MODULE_PATH

REFRESH_SECONDS = 10 * 60
RETRY_SECONDS = 60
TIMEOUT_SECONDS = 2

# How MyTimetable builds its IDs: 3202630 is "2026 Fall". Only used for terms that the
# API hasn't named.
ID_RE = re.compile(r"3(20\d\d)([123])0")
SEASONS = {"1": "Winter", "2": "Spring/Summer", "3": "Fall"}

_lock = threading.Lock()
_names = {}
_next_refresh = 0.0


def _load_rule():
    # The package itself can't be imported, because that starts the whole backend
    spec = importlib.util.spec_from_file_location("backend_terms", TERMS_MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backend_terms = _load_rule()


def _fetch_names():
    with urllib.request.urlopen(f"{API_URL}/terms", timeout=TIMEOUT_SECONDS) as reply:
        return {str(term["id"]): str(term["name"]) for term in json.load(reply)}


def _refresh_names():
    global _next_refresh
    with _lock:
        if time.monotonic() < _next_refresh:
            return
        _next_refresh = time.monotonic() + RETRY_SECONDS
        try:
            _names.update(_fetch_names())
            _next_refresh = time.monotonic() + REFRESH_SECONDS
        except Exception:
            pass  # not running, or still starting


def term_name(term_id):
    """The name of a term, or its ID if that is all there is."""
    _refresh_names()
    if term_id in _names:
        return _names[term_id]
    match = ID_RE.fullmatch(str(term_id))
    return f"{match[1]} {SEASONS[match[2]]}" if match else str(term_id)


def is_term_finished(term_id):
    """Whether seats are no longer checked for a term. False if its name isn't understood."""
    return backend_terms.is_term_finished(term_name(term_id))
