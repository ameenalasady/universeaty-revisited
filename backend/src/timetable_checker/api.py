# api.py

# --- Core Imports ---
"""
Imports necessary libraries:
- logging: For application-level logging.
- re: For regular expression operations, primarily used for validation.
- flask: The core web framework used to build the API.
- flask_limiter: For implementing rate limiting on API endpoints.
- flask_cors: To handle Cross-Origin Resource Sharing, allowing frontend applications
  hosted on different domains (like localhost or universeaty.ca) to interact with the API.
- dotenv: To load environment variables (like email credentials) from a .env file.
- time: Standard library for time-related functions (though minimally used here directly).
"""

import atexit
import logging
import os
import re
import secrets
import sqlite3
import string
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Any

import jwt
import requests
from flask import Flask, g, jsonify, redirect, request
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from limits import parse as parse_limit
from werkzeug.middleware.proxy_fix import ProxyFix

# --- Import Configuration First ---
# This module now handles path calculation and .env loading
from .config import (
    ADMIN_API_KEY,
    AUTH_TOKEN_EXPIRY_MINUTES,
    BASE_URL_MYTIMETABLE,
    DATABASE_PATH,
    DEFAULT_CHECK_INTERVAL_SECONDS,
    DEFAULT_UPDATE_INTERVAL_SECONDS,
    EMAIL_PASSWORD,
    EMAIL_SENDER,
    JWT_EXPIRY_HOURS,
    JWT_SECRET_KEY,
    MAX_COURSE_CODE_LENGTH,
    MAX_EMAIL_LENGTH,
    MAX_SECTION_KEY_LENGTH,
    MAX_TERM_ID_LENGTH,
    UNIVERSEATY_URL,
)

# --- Centralized Logging Setup ---
"""
Imports the centralized logging configuration from logging_config.py.
This sets up file and console handlers for the entire application.
Must be imported before the first logging call (and after config).
"""
from . import logging_config  # noqa: E402, F401
from .alert_links import (  # noqa: E402
    STOP_ENDPOINT_PATH,
    StopTokenExpiredError,
    StopTokenInvalidError,
    address_id,
    stop_page_url,
    verify_stop_token,
)
from .email_utils import are_alerts_paused  # noqa: E402

# --- Application-Specific Imports ---
"""
Imports the main `McMasterTimetableClient` class and necessary constants
from the accompanying `timetable_client.py` file. Handles potential
ImportError if the client file is missing, preventing the application
from starting incorrectly.
"""
try:
    from .exceptions import (
        AlreadyPendingError,
        CourseNotFoundError,
        DatabaseError,
        DataNotReadyError,
        ExternalApiError,
        InvalidInputError,
        SeatsAlreadyOpenError,
        SectionNotFoundError,
        TermNotFoundError,
        TimetableCheckerBaseError,
    )
    from .phone_numbers import describe_contacts, normalize_canadian_number
    from .terms import is_term_finished
    from .timetable_client import McMasterTimetableClient
    from .web_push import is_allowed_endpoint, read_device
except ImportError as e:
    print(f"Error: Could not import required components: {e}", file=sys.stderr)
    print(
        "Ensure 'timetable_client.py' and 'exceptions.py' exist and are in the same directory or Python path.",
        file=sys.stderr,
    )
    exit(1)

app = Flask(__name__)

app.wsgi_app = ProxyFix(
    app.wsgi_app,
    x_for=1,  # trust X-Forwarded-For
    x_proto=1,  # trust X-Forwarded-Proto
    x_host=1,  # trust X-Forwarded-Host
    x_prefix=1,
)

# --- CORS (Cross-Origin Resource Sharing) Configuration ---
"""
Configures CORS settings for the Flask application. This is crucial for allowing
web browsers on specified domains (like localhost for development or the production
frontend domain) to make requests to this API, which might be served from a different
origin. It defines allowed origins using regular expressions for flexibility and enables
support for credentials (like cookies or authorization headers) if needed.
"""
# Allows http://localhost:<any_port>, http://127.0.0.1:<any_port>, and exact production origins
allowed_origins = [
    r"^http://localhost(:\d+)?$",
    r"^http://127\.0\.0\.1(:\d+)?$",
    r"^https://universeaty\.ca$",
    r"^https://www\.universeaty\.ca$",
]
# Apply CORS globally to the app with the specified origins and credential support
CORS(app, origins=allowed_origins, supports_credentials=True)

# --- Logging Configuration ---
"""
Configures logging for the application. It uses Flask's default logger ('werkzeug')
and sets a basic configuration for log level (INFO) and message format. This ensures
that requests and important application events are logged for monitoring and debugging.
THIS IS NOW HANDLED BY logging_config.py
"""
log = logging.getLogger(__name__)

# --- Rate Limiting Setup ---
"""
Initializes and configures Flask-Limiter to protect the API against abuse
by limiting the number of requests a client (identified by IP address) can make
within certain time windows. Sets default limits and uses in-memory storage
(suitable for development/single-instance deployments; consider Redis for production).
"""
limiter = Limiter(
    get_remote_address,  # Function to identify the client (by remote IP)
    app=app,
    default_limits=[
        "300 per hour",
        "45 per minute",
        "3 per second",
    ],  # Global default limits
    storage_uri=os.getenv(
        "REDIS_URL", "memory://"
    ),  # Storage backend for rate limit counts
    strategy="fixed-window",  # Rate limiting strategy
)

# --- Instantiate the Timetable Client ---
"""
Creates an instance of the McMasterTimetableClient, which handles all interactions
with the timetable data and watch requests. Includes a critical check to ensure
the email password environment variable is set, as notifications are a core feature.
Logs the initialization process and handles potential exceptions during client setup,
setting the client variable to None if initialization fails, which is checked later
in API endpoints.
"""
log.info("Initializing McMasterTimetableClient...")
client = None
try:
    if not EMAIL_PASSWORD or not EMAIL_SENDER:
        log.critical(
            "CRITICAL: EMAIL_SENDER or EMAIL_PASSWORD not set (via config). Email notifications will fail. Watch requests will be disabled."
        )
    client = McMasterTimetableClient(
        base_url=BASE_URL_MYTIMETABLE,
        db_path=DATABASE_PATH,
        update_interval=DEFAULT_UPDATE_INTERVAL_SECONDS,
        check_interval=DEFAULT_CHECK_INTERVAL_SECONDS,
    )
    atexit.register(client.shutdown)
    log.info(
        "McMasterTimetableClient initialized successfully. Shutdown hook registered."
    )

except Exception as e:
    log.critical(f"Failed to initialize McMasterTimetableClient: {e}", exc_info=True)
    client = None

# --- Request/Response Lifecycle Hooks ---
"""
Uses Flask decorators to perform actions at different stages of the request lifecycle:
- @app.before_request: Logs request start time and basic info.
- @app.after_request (log_response_info): Logs request completion, status, and duration.
- @app.after_request (add_caching_headers): Adds appropriate Cache-Control headers based on endpoint/status.
- @app.teardown_request: Logs any exceptions that occurred during request handling.

Note: Flask calls `after_request` handlers in reverse order of definition.
Therefore, `add_caching_headers` runs *before* `log_response_info`, allowing
the logger to see the final response state including cache headers if needed (though
current log message doesn't include headers).
"""


@app.before_request
def log_request_info():
    """Logs information *before* the request is processed."""
    g.start_time = time.time()  # Store start time for duration calculation
    log.info(
        f"Request Start: {request.method} {request.path} from {request.remote_addr}"
    )
    # Optional: Log headers or body (use with caution for sensitive data)
    # log.debug(f"Request Headers: {dict(request.headers)}")
    # if request.is_json:
    #     try:
    #         log.debug(f"Request JSON: {request.get_json(silent=True)}") # silent=True prevents crash on bad JSON
    #     except Exception:
    #         log.warning("Could not parse request JSON for logging.")
    # elif request.form:
    #     log.debug(f"Request Form: {request.form.to_dict()}")


@app.after_request
def log_response_info(response):
    """
    Logs information *after* the request has been processed successfully.
    """
    duration_ms = (
        (time.time() - g.start_time) * 1000 if hasattr(g, "start_time") else -1
    )
    log.info(
        f"Request End: {request.method} {request.path} from {request.remote_addr} "
        f"- Status: {response.status_code} - Duration: {duration_ms:.2f}ms"
    )
    # Optional: Log response data (careful with size/sensitivity)
    # if response.is_json:
    #     try:
    #         log.debug(f"Response JSON: {response.get_json()}")
    #     except Exception:
    #         log.debug("Could not get response JSON for logging.")
    return response  # Must return the response


@app.after_request
def add_caching_headers(response):
    """
    Adds appropriate Caching headers to the response *after* the request
    has been processed successfully, based on the endpoint and status code.
    """
    path = request.path
    # Apply appropriate Cache-Control directives based on endpoint and status
    if request.method == "GET" and 200 <= response.status_code < 300:
        if path == "/health" or path == "/admin/health":
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"  # HTTP/1.0 compatibility
            response.headers["Expires"] = "0"  # Proxies
        elif path == "/terms":
            # Terms change very infrequently
            response.headers["Cache-Control"] = (
                "public, max-age=3600"  # Cache for 1 hour
            )
        elif re.match(r"/terms/\d+/courses$", path):
            # Course list for a term is relatively stable during the term
            response.headers["Cache-Control"] = (
                "public, max-age=600"  # Cache for 10 minutes
            )
        elif re.match(r"/terms/\d+/courses/.+$", path):
            # Course details (especially seats) change frequently
            response.headers["Cache-Control"] = (
                "public, max-age=60"  # Cache for 1 minute
            )
        elif path == "/termbundle":
            # Termbundle labels (academic groups, attributes, holidays) change infrequently
            response.headers["Cache-Control"] = (
                "public, max-age=3600"  # Cache for 1 hour
            )
        elif path in ("/sms", "/push", "/alerts/status"):
            response.headers["Cache-Control"] = "public, max-age=60"
        else:
            # Default for other successful GET requests: force revalidation
            response.headers["Cache-Control"] = "no-cache"
    elif response.status_code >= 400 or request.method not in [
        "GET",
        "HEAD",
    ]:  # Apply to non-GET/HEAD too
        # Ensure errors and non-cacheable methods (like POST, PUT, DELETE) are not cached
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"

    return response  # Must return the response


@app.teardown_request
def log_exception_info(exception=None):
    """Logs any exception that occurred during the request handling."""
    # This runs *after* the response is sent, even if an exception occurred.
    # Note: Standard Flask error handlers (@app.errorhandler) usually log exceptions too.
    # This provides an additional layer, especially for unhandled ones or issues
    # during response generation *after* the main view function returns.
    if exception is not None:
        duration_ms = (
            (time.time() - g.start_time) * 1000 if hasattr(g, "start_time") else -1
        )
        log.error(
            f"Request Exception: {request.method} {request.path} from {request.remote_addr} "
            f"- Duration: {duration_ms:.2f}ms - Exception: {exception}",
            exc_info=exception,  # Provide full traceback for errors
        )


# --- Helper Functions ---
"""
Contains utility functions used by the API endpoints:
- is_valid_email: Performs basic regex validation for email address format.
- get_client_or_abort: Checks if the `client` object was successfully initialized.
  If not, it logs an error and returns a standardized 503 Service Unavailable
  JSON response tuple, preventing endpoints from proceeding without a working client.
  Otherwise, it returns the client instance.
"""


def is_valid_email(email):
    """Basic email format validation using regex."""
    if not email or not isinstance(email, str):
        return False
    # Stricter regex to disallow consecutive dots in domain and ensure domain labels are valid
    # This regex is more robust against common invalid patterns like "foo@bar..com"
    return (
        re.match(
            r"^[a-zA-Z0-9._%+-]+@(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}$",
            email,
        )
        is not None
    )


def read_contacts(data, sms):
    """
    Reads whom a new watch is for from a request body: "email", and "phone" to text them
    too. Sending "phone" means that the person entered it in the Watch popup to get texts.

    Returns the lowercase email address, the number in E.164 form or None, and what to
    tell a person whose number can't be used now. Their watch then only emails.
    Raises InvalidInputError.
    """
    # The values aren't logged, as people can mix up the two fields
    email = data.get("email")
    if email in (None, ""):
        raise InvalidInputError("Enter your email. A phone number is optional.")
    if not isinstance(email, str):
        raise InvalidInputError("Invalid 'email' format (must be a string).")
    if len(email) > MAX_EMAIL_LENGTH:
        raise InvalidInputError(
            f"Provided 'email' exceeds maximum length of {MAX_EMAIL_LENGTH} characters."
        )
    if not is_valid_email(email):
        raise InvalidInputError("Invalid 'email' format.")
    email = email.lower()

    raw_phone = data.get("phone")
    if raw_phone in (None, ""):
        return email, None, ""
    phone = normalize_canadian_number(raw_phone)
    if not phone:
        raise InvalidInputError(
            "Enter a Canadian mobile number with its area code, like 905 555 0123."
        )
    if problem := sms.problem(phone):
        return email, None, f" {problem} This alert will come by email only."
    return email, phone, ""


def count_phone_watches():
    """How many watches with a phone number the current request asks for."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data.get("phone"):
        return 0
    section_keys = data.get("section_keys")
    return max(1, len(section_keys)) if isinstance(section_keys, list) else 1


# Anyone can enter any number, so this keeps one visitor from using up the texts. It is
# loose enough for a few people behind one address.
phone_watch_limit = limiter.shared_limit(
    "100 per day",
    scope="phone-watches",
    cost=count_phone_watches,
    exempt_when=lambda: not count_phone_watches(),
    deduct_when=lambda response: response.status_code < 300,
    error_message="Too many watches with a phone number today. Use only an email address.",
)


# How often notifications can be turned on for a device, an address and from one IP
# address, which a whole campus can share. Each new watch counts as one time.
PUSH_LIMIT = parse_limit("100 per day")
PUSH_LIMIT_IP = parse_limit("500 per day")


def may_notify(email, device):
    """Counts one more time, and returns whether that is within all limits."""
    checks = (
        (PUSH_LIMIT_IP, get_remote_address()),
        (PUSH_LIMIT, address_id(email)),
        (PUSH_LIMIT, address_id(device.endpoint)),
    )
    return all([limiter.limiter.hit(limit, "push", key) for limit, key in checks])


def read_watch_device(data, email, push):
    """
    Reads the optional "push" of a request for a new watch: the subscription of the
    browser it is made in, to notify that device too.

    Returns the device or None, and what to tell a person whose device can't be notified.
    That is never an error, because the watch works without it.
    """
    subscription = data.get("push")
    if not subscription:
        return None, ""
    device = read_device(subscription) if push.public_key else None
    if not device or not may_notify(email, device):
        return None, " This device won't be notified."
    return device, ""


def get_client_or_abort():
    """Checks client availability, returns client instance or error response tuple."""
    if client is None:
        log.error(
            "API request failed because McMasterTimetableClient is not initialized."
        )
        # Return a tuple that Flask can convert into a Response
        return jsonify(
            {"error": "Service temporarily unavailable. Client initialization failed."}
        ), 503
    return client  # Return the initialized client instance


# --- Authentication Decorator ---
def require_admin_key(f):
    """Decorator to require a valid admin API key for an endpoint."""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        provided_key = None
        auth_header = request.headers.get("Authorization")
        api_key_header = request.headers.get(
            "X-Admin-API-Key"
        )  # Support custom header too

        if auth_header and auth_header.startswith("Bearer "):
            provided_key = auth_header.split("Bearer ")[1]
        elif api_key_header:
            provided_key = api_key_header

        # Check if the key is configured on the server *and* if a key was provided
        if not ADMIN_API_KEY:
            log.error(
                "Admin endpoint accessed, but ADMIN_API_KEY is not configured on server (via config)."
            )
            return jsonify(
                {"error": "Configuration error: Endpoint protection not set up."}
            ), 503  # Service Unavailable

        if not provided_key:
            log.warning(
                f"Missing API key for protected endpoint {request.path} from {request.remote_addr}"
            )
            return jsonify({"error": "Unauthorized: API key required."}), 401

        # Use secrets.compare_digest for timing-attack resistance
        if secrets.compare_digest(provided_key, ADMIN_API_KEY):
            return f(
                *args, **kwargs
            )  # Key is valid, proceed with the endpoint function
        else:
            log.warning(
                f"Invalid API key provided for protected endpoint {request.path} from {request.remote_addr}"
            )
            return jsonify(
                {"error": "Forbidden: Invalid API key."}
            ), 403  # Key provided but incorrect

    return decorated_function


def require_jwt_auth(f):
    """Decorator to require a valid JWT session cookie for user endpoints."""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        token = request.cookies.get("session")
        if not token:
            return jsonify({"error": "Unauthorized: No session token provided."}), 401
        try:
            payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=["HS256"])
            g.user_email = payload.get("sub")
            # Sessions of people who signed in by phone have something else here
            if not g.user_email or "@" not in g.user_email:
                raise jwt.InvalidTokenError("Not an email session.")
        except jwt.ExpiredSignatureError:
            return jsonify({"error": "Session expired. Please log in again."}), 401
        except jwt.InvalidTokenError:
            return jsonify({"error": "Invalid session token."}), 401
        return f(*args, **kwargs)

    return decorated_function


# --- API Endpoints ---


@app.route("/health", methods=["GET"])
@limiter.limit(
    "15 per minute; 5 per 10 seconds"
)  # Slightly more lenient limit than detailed
def simple_health_check():
    """
    Endpoint: GET /health
    Purpose: Provides a minimal health status, indicating if the core client is initialized.
    Checks:
        - Client Initialization: If the core Timetable Client seems to be running.
    Rate Limit: 15 requests per minute; 5 per 10 seconds per IP.
    Responses:
        - 200 OK: {"status": "ok"} - Client is initialized.
        - 503 Service Unavailable: {"status": "unavailable"} - Client failed to initialize.
    Cache: No-cache (set in add_caching_headers).
    """
    log.info("Simple health check requested.")
    client_or_error = get_client_or_abort()

    if isinstance(client_or_error, tuple):
        # get_client_or_abort returned an error response (jsonify({...}), 503)
        # Return a simplified status for the public endpoint
        log.warning(
            "Simple health check: Client not initialized. Reporting unavailable."
        )
        return jsonify({"status": "unavailable"}), 503
    else:
        # Client is initialized
        log.debug("Simple health check: Client initialized. Reporting ok.")
        return jsonify({"status": "ok"}), 200


@app.route("/admin/health", methods=["GET"])
@require_admin_key
@limiter.limit("10 per minute; 3 per 10 seconds")
def detailed_health_check():
    """
    Endpoint: GET /admin/health
    Purpose: Provides a *detailed* health status of the API and its components (Admin Only).
    Checks:
        - Client Initialization: If the core Timetable Client is running.
        - Data Readiness: If essential data like academic terms seems loaded.
        - Database Connection: If the watch request database is accessible.
        - Background Threads: If the data update and watch check threads are active.
        - Email Configuration: If email credentials for notifications are set.
        - Fetcher Status: Basic check if the external data fetcher component is initialized.
    Security: Protected by ADMIN_API_KEY.
    Rate Limit: 10 requests per minute; 3 per 10 seconds per IP.
    Responses:
        - 200 OK: {"status": "healthy" | "degraded", "details": {...}}
        - 503 Service Unavailable: {"status": "unhealthy", "details": {...}}
        - 401 Unauthorized: Missing API key.
        - 403 Forbidden: Invalid API key.
    Cache: No-cache (set in add_caching_headers).
    """
    log.info("Detailed health check requested (Admin).")
    start_time = time.time()

    details = {
        "client_initialized": None,
        "data_readiness": {
            "terms_loaded": None,
            "courses_loaded": None,
        },
        "database_connection": None,
        "background_threads": {"updater_alive": None, "checker_alive": None},
        "email_configuration": None,
        "fetcher_status": None,  # Added check
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        "check_duration_ms": None,
    }
    # Status hierarchy: healthy -> degraded -> unhealthy
    overall_status = "healthy"  # Start optimistic
    status_code = 200
    active_client = None  # Define here for broader scope

    # --- Check 1: Client Initialization (Critical) ---
    client_or_error = get_client_or_abort()
    if isinstance(client_or_error, tuple):
        # get_client_or_abort returned an error response (jsonify({...}), 503)
        details["client_initialized"] = False
        # Mark subsequent dependent checks as skipped
        details["data_readiness"]["terms_loaded"] = "skipped"
        details["data_readiness"]["courses_loaded"] = "skipped"
        details["database_connection"] = "skipped"
        details["background_threads"]["updater_alive"] = "skipped"
        details["background_threads"]["checker_alive"] = "skipped"
        details["fetcher_status"] = "skipped"
        # Check email config directly from imported values
        details["email_configuration"] = (
            "ok" if EMAIL_PASSWORD and EMAIL_SENDER else "missing_credentials"
        )
        overall_status = "unhealthy"
        status_code = 503
        log.warning(
            "Detailed health check: Client not initialized. Reporting unhealthy."
        )
    else:
        # Client is initialized
        active_client = client_or_error  # Assign the actual client object
        details["client_initialized"] = True
        log.debug("Detailed health check: Client initialized.")

        # --- Checks depending on initialized client ---

        # Check 2: Data Readiness (Terms - Degraded if not ready)
        try:
            terms = active_client.get_terms()  # Uses lock, returns copy
            if terms and isinstance(terms, list) and len(terms) > 0:
                details["data_readiness"]["terms_loaded"] = True
                log.debug(f"Detailed health check: Terms loaded ({len(terms)} found).")
            else:
                details["data_readiness"]["terms_loaded"] = False
                if overall_status == "healthy":
                    overall_status = "degraded"
                log.warning(
                    "Detailed health check: Terms list is empty or not loaded. Reporting degraded."
                )
        except Exception as e:
            details["data_readiness"]["terms_loaded"] = f"error: {type(e).__name__}"
            if overall_status == "healthy":
                overall_status = "degraded"
            log.error(
                f"Detailed health check: Error checking terms: {e}", exc_info=True
            )

        # Check 2b: Data Readiness (Courses - Degraded if not ready)
        try:
            # Check if the courses dictionary is populated for *any* term
            courses_data = active_client.get_courses()  # Gets dict copy
            if (
                courses_data
                and isinstance(courses_data, dict)
                and any(bool(v) for v in courses_data.values())
            ):
                details["data_readiness"]["courses_loaded"] = True
                total_courses = sum(len(v) for v in courses_data.values())
                log.debug(
                    f"Detailed health check: Courses loaded ({len(courses_data)} terms, {total_courses} total courses)."
                )
            else:
                details["data_readiness"]["courses_loaded"] = False
                if overall_status == "healthy":
                    overall_status = "degraded"
                log.warning(
                    "Detailed health check: Courses data structure is empty or contains no course lists. Reporting degraded."
                )
        except Exception as e:
            details["data_readiness"]["courses_loaded"] = f"error: {type(e).__name__}"
            if overall_status == "healthy":
                overall_status = "degraded"
            log.error(
                f"Detailed health check: Error checking courses: {e}", exc_info=True
            )

        # Check 3: Database Connectivity (Critical - Unhealthy if failed)
        try:
            db_ok = active_client.storage.check_connection()
            if db_ok:
                details["database_connection"] = "ok"
                log.debug("Detailed health check: Database connection successful.")
            else:
                details["database_connection"] = "error"
                overall_status = "unhealthy"  # Database is critical
                status_code = 503
                log.error(
                    "Detailed health check: Database connection failed. Reporting unhealthy."
                )
        except AttributeError:
            details["database_connection"] = "error: storage component missing"
            overall_status = "unhealthy"
            status_code = 503
            log.error(
                "Detailed health check: Client object missing 'storage' attribute."
            )
        except Exception as e:
            details["database_connection"] = f"error: {type(e).__name__}"
            overall_status = "unhealthy"  # Assume DB error is critical
            status_code = 503
            log.error(
                f"Detailed health check: Unexpected error checking database connection: {e}",
                exc_info=False,
            )

        # Check 4: Background Thread Status (Degraded if failed)
        try:
            updater_thread = getattr(active_client, "update_thread", None)
            checker_thread = getattr(active_client, "check_thread", None)

            updater_alive = (
                isinstance(updater_thread, threading.Thread)
                and updater_thread.is_alive()
            )
            checker_alive = (
                isinstance(checker_thread, threading.Thread)
                and checker_thread.is_alive()
            )

            details["background_threads"]["updater_alive"] = updater_alive
            details["background_threads"]["checker_alive"] = checker_alive

            if not updater_alive:
                if overall_status == "healthy":
                    overall_status = "degraded"
                log.warning(
                    "Detailed health check: Term/Course Updater thread is not alive. Reporting degraded."
                )
            else:
                log.debug("Detailed health check: Term/Course Updater thread is alive.")

            if not checker_alive:
                if overall_status == "healthy":
                    overall_status = "degraded"
                log.warning(
                    "Detailed health check: Watch Checker thread is not alive. Reporting degraded."
                )
            else:
                log.debug("Detailed health check: Watch Checker thread is alive.")

        except Exception as e:
            details["background_threads"]["updater_alive"] = (
                f"error: {type(e).__name__}"
            )
            details["background_threads"]["checker_alive"] = (
                f"error: {type(e).__name__}"
            )
            if overall_status == "healthy":
                overall_status = "degraded"  # Consider thread check failure as degraded
            log.error(
                f"Detailed health check: Error checking background threads: {e}",
                exc_info=False,
            )

        # Check 5: Fetcher Status (Basic init check - Degraded if failed)
        try:
            fetcher = getattr(active_client, "fetcher", None)
            if (
                fetcher
                and hasattr(fetcher, "session")
                and isinstance(fetcher.session, requests.Session)
            ):
                details["fetcher_status"] = "initialized"
                log.debug(
                    "Detailed health check: Fetcher component appears initialized."
                )
            else:
                details["fetcher_status"] = "not_initialized_or_missing"
                if overall_status == "healthy":
                    overall_status = "degraded"
                log.warning(
                    "Detailed health check: Fetcher component missing or not initialized properly. Reporting degraded."
                )
        except Exception as e:
            details["fetcher_status"] = f"error: {type(e).__name__}"
            if overall_status == "healthy":
                overall_status = "degraded"
            log.error(
                f"Detailed health check: Error checking fetcher status: {e}",
                exc_info=False,
            )

    # --- Check 6: Email Configuration (Performed regardless of client state - Degraded if missing) ---
    if EMAIL_PASSWORD and EMAIL_SENDER:
        details["email_configuration"] = "ok"
        log.debug("Detailed health check: Email configuration appears ok.")
    else:
        details["email_configuration"] = "missing_credentials"
        if overall_status == "healthy":
            overall_status = "degraded"
        log.warning(
            "Detailed health check: Email credentials (PASSWORD/EMAIL_SENDER) missing (via config). Reporting degraded (if not already unhealthy)."
        )

    # --- Final Response ---
    duration_ms = (time.time() - start_time) * 1000
    details["check_duration_ms"] = round(duration_ms, 2)
    log.info(
        f"Detailed health check completed in {duration_ms:.2f}ms. Final Status: {overall_status} (HTTP {status_code})"
    )
    return jsonify({"status": overall_status, "details": details}), status_code


@app.route("/terms", methods=["GET"])
@limiter.limit("60 per minute; 5 per second")
def get_terms():
    """
    Endpoint: GET /terms
    Purpose: Retrieves the list of available academic term resources.
    Rate Limit: 60 requests per minute; 5 per second per IP.
    Responses:
        - 200 OK: JSON array of term objects (e.g., [{"id": "3202630", "name": "2026 Fall", "finished": false}, ...]).
                  Finished terms are over and can't be watched any more.
        - 503 Service Unavailable: If the timetable client is not initialized.
        - 500 Internal Server Error: If an unexpected error occurs during retrieval.
    Cache: Public, 1 hour max-age (set in add_caching_headers).
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    try:
        terms = active_client.get_terms()
        log.debug(f"Retrieved {len(terms)} terms for /terms endpoint.")
        return jsonify(
            [{**term, "finished": is_term_finished(term["name"])} for term in terms]
        )
    except Exception as e:
        log.error(f"Error in /terms endpoint: {e}", exc_info=True)
        return jsonify({"error": "An internal error occurred retrieving terms."}), 500


@app.route("/termbundle", methods=["GET"])
@limiter.limit("30 per minute; 5 per second")
def get_termbundle():
    """
    Endpoint: GET /termbundle
    Purpose: Returns academic group names, course attribute labels, and holiday schedules.
    Rate Limit: 30 requests per minute; 5 per second per IP.
    Responses:
        - 200 OK: JSON object with academic_groups, course_attributes, holiday_schedules.
        - 503 Service Unavailable: If the timetable client is not initialized.
    Cache: Public, 1 hour max-age.
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    try:
        tb = active_client.get_termbundle()
        return jsonify(tb)
    except Exception as e:
        log.error(f"Error in /termbundle endpoint: {e}", exc_info=True)
        return jsonify(
            {"error": "An internal error occurred retrieving termbundle data."}
        ), 500


@app.route("/terms/<string:term_id>/courses", methods=["GET"])
@limiter.limit("60 per minute; 5 per second")
def get_term_courses(term_id):
    """
    Endpoint: GET /terms/<term_id>/courses
    Purpose: Retrieves the list of available course code strings for a specific academic term.
    Path Parameter:
        - term_id (string): The numeric identifier for the term resource.
    Rate Limit: 60 requests per minute; 5 per second per IP.
    Input Validation: Checks if term_id is numeric and exists.
    Responses:
        - 200 OK: JSON array of course code strings (e.g., ["COMPSCI 1JC3", "MATH 1ZA3", ...]).
        - 400 Bad Request: If term_id format is invalid.
        - 404 Not Found: If the specified term_id does not exist.
        - 503 Service Unavailable: If the timetable client is not initialized or course data for the term isn't ready yet.
        - 500 Internal Server Error: For other unexpected errors.
    Cache: Public, 10 minutes max-age (set in add_caching_headers).
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    if not term_id.isdigit():
        log.warning(f"Invalid term ID format requested: {term_id}")
        return jsonify({"error": "Invalid term ID format. Must be numeric."}), 400

    try:
        # Validate term existence by checking against the client's known terms
        available_terms = {t["id"] for t in active_client.get_terms()}
        if term_id not in available_terms:
            log.warning(f"Term ID '{term_id}' requested but not found.")
            return jsonify({"error": f"Term ID '{term_id}' not found."}), 404

        courses = active_client.get_courses(term_id)
        # Handle case where client might return None if data isn't loaded yet
        # get_courses returns None if term exists in cache but courses list is None
        if courses is None:
            log.warning(
                f"Course data requested but not available for term '{term_id}'."
            )
            return jsonify(
                {
                    "error": f"Course data not available for term '{term_id}'. Check back later."
                }
            ), 503

        log.debug(f"Retrieved {len(courses)} courses for term {term_id}.")
        return jsonify(courses)
    except Exception as e:
        log.error(f"Error in /terms/{term_id}/courses endpoint: {e}", exc_info=True)
        return jsonify({"error": "An internal error occurred retrieving courses."}), 500


@app.route("/terms/<string:term_id>/courses/<path:course_code>", methods=["GET"])
@limiter.limit("100 per hour; 15 per minute; 2 per second")
def fetch_course_details(term_id, course_code):
    """
    Endpoint: GET /terms/<term_id>/courses/<course_code>
    Purpose: Retrieves the detailed representation of a specific course resource
             within a given term, including section information (lectures, labs, tutorials, seats).
    Path Parameters:
        - term_id (string): The numeric identifier for the term resource.
        - course_code (path string): The course code identifier for the course resource (e.g., "COMPSCI 1JC3").
          Using <path:> allows for potential slashes or other special characters if they ever occur in course codes.
    Rate Limit: 100 per hour; 15 per minute; 2 per second per IP.
    Input Validation: Checks term ID format, basic course code format, term existence,
                     and course existence within the term. Normalizes course code (uppercase).
    Responses:
        - 200 OK: JSON object containing the representation of the course, typically mapping section types
                  ('LEC', 'LAB', 'TUT') to lists of section details.
        - 400 Bad Request: If term_id or course_code format is invalid.
        - 404 Not Found: If the term_id is invalid, the course code is not found in the term,
                         or if details couldn't be retrieved (e.g., no sections listed).
        - 503 Service Unavailable: If the timetable client is not initialized or course list for the term is unavailable.
        - 500 Internal Server Error: For other unexpected errors.
    Cache: Public, 1 minute max-age (set in add_caching_headers).
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    if not term_id.isdigit():
        return jsonify({"error": "Invalid term ID format. Must be numeric."}), 400

    # Basic validation for course code format (allows letters, numbers, spaces, hyphens)
    if not course_code or not re.match(r"^[A-Za-z0-9 -]+$", course_code.strip()):
        log.warning(f"Invalid course code format received: '{course_code}'")
        return jsonify({"error": "Invalid course code format."}), 400

    # Normalize code for consistent lookups
    normalized_course_code = course_code.strip().upper()
    # Further normalize spaces if applicable (e.g., "COMPSCI  1JC3" -> "COMPSCI 1JC3")
    normalized_course_code = " ".join(normalized_course_code.split())

    try:
        # Validate term existence
        available_terms = {t["id"] for t in active_client.get_terms()}
        if term_id not in available_terms:
            log.warning(
                f"Term ID '{term_id}' not found during course detail request for '{normalized_course_code}'."
            )
            return jsonify({"error": f"Term ID '{term_id}' not found."}), 404

        # Validate course existence within the term before fetching details
        courses_in_term = active_client.get_courses(term_id)

        if (
            courses_in_term is None
        ):  # Check if course list is None (meaning not loaded yet)
            log.warning(
                f"Course list not ready for term {term_id} during detail request for '{normalized_course_code}'."
            )
            return jsonify(
                {
                    "error": f"Course list for term '{term_id}' is not ready. Please try again shortly."
                }
            ), 503
        if normalized_course_code not in courses_in_term:
            log.warning(
                f"Course code '{normalized_course_code}' not found in term '{term_id}'."
            )
            return jsonify(
                {
                    "error": f"Course code '{normalized_course_code}' not found in term '{term_id}'."
                }
            ), 404

        # Fetch details using the fetcher component of the client
        log.info(
            f"Fetching details for course '{normalized_course_code}' in term {term_id}."
        )
        # Use fetch_course_details_full to get offering metadata + combinations
        full_details = active_client.fetcher.fetch_course_details_full(
            term_id, [normalized_course_code]
        )

        course_result = full_details.get(normalized_course_code)
        course_detail_data = course_result.get("sections") if course_result else None
        offering = course_result.get("offering") if course_result else None

        # Check if details were found (handles empty results or API issues for that specific course)
        # The current check `if not course_detail_data:` correctly handles {} or {course_code: {}}
        if not course_detail_data:
            log.warning(
                f"Details requested but not found or empty for '{normalized_course_code}' in term {term_id}."
            )
            # Return 404 if the course *exists* but details/sections are empty/unavailable from the source
            return jsonify(
                {
                    "error": f"Could not retrieve details for course '{normalized_course_code}' in term '{term_id}'. It might have no sections listed or data is currently unavailable."
                }
            ), 404

        # Build the response: sections keyed by block type + offering metadata
        response_body: dict[str, Any] = dict(course_detail_data)
        if offering and offering.get("title"):
            if "offering" in response_body:
                log.warning(
                    "Course detail response contains a block type named 'offering'; "
                    "skipping offering metadata to avoid overwriting section data."
                )
            else:
                response_body["offering"] = offering
            # Cache the offering in storage for future use
            try:
                active_client.storage.upsert_course_offering(
                    term_id, normalized_course_code, offering
                )
            except Exception:
                log.debug("Failed to cache offering (non-critical)", exc_info=True)

        return jsonify(response_body)

    except Exception as e:  # General exception catch remains
        log.error(
            f"Error in /terms/{term_id}/courses/{course_code} endpoint: {e}",
            exc_info=True,
        )
        return jsonify(
            {"error": "An internal error occurred retrieving course details."}
        ), 500


@app.route("/watch", methods=["POST"])
@limiter.limit("30 per hour; 10 per minute; 3 per 10 seconds")
@phone_watch_limit
def add_watch_request():
    """
    Endpoint: POST /watch
    Purpose: Creates a new watch resource, requesting notifications for a specific course section.
             The client will periodically check and send an email, and a text message if
             there is a phone number, when seats open.
    Rate Limit: 30 requests per hour; 10 per minute; 3 per 10 seconds per IP. Also 100
                watches with a phone number per day per IP, together with /watch/batch.
    Request Body: JSON payload representing the watch request with required string fields:
        - email: User's email address.
        - phone: Optional Canadian mobile number, to get a text as well.
        - push: Optional push subscription of the browser (PushSubscription.toJSON()), to
                get a notification on this device as well. If it can't be used, the watch
                is added without it, and the message says so.
        - term_id: Numeric string term identifier.
        - course_code: Course code string (e.g., "COMPSCI 1JC3").
        - section_key: Unique identifier string for the specific lecture/lab/tutorial section.
    Input Validation: Checks for JSON format, required fields, valid email/term/course/section formats,
                     term existence, course existence within the term, email notification system configuration,
                     **and input field lengths.**  # <--- Updated docstring
                     Uses specific exceptions for error handling.
    Responses:
        - 201 Created: {"message": "Successfully added watch request...", "request_id": ...} on new success.
        - 200 OK: {"message": "Successfully reactivated...", "request_id": ...} if request was reactivated,
                  or if the number was added to a pending request that had none.
        - 400 Bad Request: Invalid JSON, missing fields, invalid data formats or lengths (handled by InvalidInputError),
                           term/course/section not found (handled by *NotFoundError),
                           the term being finished (handled by InvalidInputError),
                           or trying to watch an already open section (handled by SeatsAlreadyOpenError).
        - 409 Conflict: If the user already has a pending watch request (handled by AlreadyPendingError).
        - 503 Service Unavailable: If the timetable client or email notification system is not configured/ready,
                                   or if external API/data is unavailable (handled by DataNotReadyError, ExternalApiError).
        - 500 Internal Server Error: For unexpected errors during processing or database interaction (handled by DatabaseError or generic Exception).
    Cache: No-store (POST request, set in add_caching_headers).
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    # --- Pre-flight Check: Email Configuration ---
    if not EMAIL_PASSWORD or not EMAIL_SENDER:
        log.error(
            "Attempted to add watch request, but email sender or password is not configured (via config)."
        )
        return jsonify(
            {
                "error": "Cannot add watch request: Notification system is not configured correctly."
            }
        ), 503

    # --- Request Body Validation ---
    if not request.is_json:
        return jsonify({"error": "Invalid request format. JSON payload required."}), 400

    data = request.get_json()
    required_fields = ["term_id", "course_code", "section_key"]
    missing_fields = [
        field for field in required_fields if field not in data or data[field] is None
    ]
    if missing_fields:
        return jsonify(
            {"error": f"Missing required fields: {', '.join(missing_fields)}"}
        ), 400

    # Basic format validation (more robust validation happens in client)
    term_id = data.get("term_id")
    course_code = data.get("course_code")
    section_key = data.get("section_key")

    # Simple pre-validation before hitting client logic
    try:
        email, phone, note = read_contacts(data, active_client.sms)
    except InvalidInputError as e:
        log.warning(f"/watch request failed: {e}")
        return jsonify({"error": str(e)}), 400
    device, device_note = read_watch_device(data, email, active_client.push)
    note += device_note

    if not isinstance(term_id, str):  # Check type first
        log.warning(
            f"/watch request failed: 'term_id' is not a string ({type(term_id)})."
        )
        return jsonify({"error": "Invalid 'term_id' format (must be a string)."}), 400
    if len(term_id) > MAX_TERM_ID_LENGTH:
        log.warning(
            f"/watch request failed: 'term_id' length ({len(term_id)}) exceeds limit ({MAX_TERM_ID_LENGTH}). Term ID: {term_id}"
        )
        return jsonify(
            {
                "error": f"Provided 'term_id' exceeds maximum length of {MAX_TERM_ID_LENGTH} characters."
            }
        ), 400
    if not term_id.isdigit():
        log.warning(
            f"/watch request failed: 'term_id' is not numeric. Term ID: {term_id}"
        )
        return jsonify(
            {"error": "Invalid 'term_id' format (must be numeric string)."}
        ), 400

    if not isinstance(course_code, str):  # Check type first
        log.warning(
            f"/watch request failed: 'course_code' is not a string ({type(course_code)})."
        )
        return jsonify(
            {"error": "Invalid 'course_code' format (must be a string)."}
        ), 400
    if len(course_code) > MAX_COURSE_CODE_LENGTH:
        log.warning(
            f"/watch request failed: 'course_code' length ({len(course_code)}) exceeds limit ({MAX_COURSE_CODE_LENGTH}). Course Code: {course_code[:20]}..."
        )  # Log prefix
        return jsonify(
            {
                "error": f"Provided 'course_code' exceeds maximum length of {MAX_COURSE_CODE_LENGTH} characters."
            }
        ), 400
    if not course_code.strip():
        log.warning("/watch request failed: 'course_code' is missing or empty.")
        return jsonify({"error": "Missing or empty 'course_code'."}), 400

    if not isinstance(section_key, str):  # Check type first
        log.warning(
            f"/watch request failed: 'section_key' is not a string ({type(section_key)})."
        )
        return jsonify(
            {"error": "Invalid 'section_key' format (must be a string)."}
        ), 400
    if len(section_key) > MAX_SECTION_KEY_LENGTH:
        log.warning(
            f"/watch request failed: 'section_key' length ({len(section_key)}) exceeds limit ({MAX_SECTION_KEY_LENGTH}). Section Key: {section_key[:20]}..."
        )  # Log prefix
        return jsonify(
            {
                "error": f"Provided 'section_key' exceeds maximum length of {MAX_SECTION_KEY_LENGTH} characters."
            }
        ), 400
    if not section_key.strip():
        log.warning("/watch request failed: 'section_key' is missing or empty.")
        return jsonify({"error": "Missing or empty 'section_key'."}), 400

    # Normalize course code for client
    normalized_course_code = " ".join(course_code.strip().upper().split())

    log.info(
        f"Processing watch request from {describe_contacts(email, phone)} for {normalized_course_code} [{section_key}] in term {term_id}"
    )

    # --- Call Client Method with Exception Handling ---
    try:
        # Client method now returns (message, request_id) on success
        # or raises specific exceptions on failure.
        success_message, request_id = active_client.add_course_watch_request(
            email=email,
            phone=phone,
            term_id=term_id,
            course_code=normalized_course_code,
            section_key=section_key.strip(),  # Normalize section key
            device=device,
        )

        log.info(
            f"Successfully processed watch request. Client message: {success_message}"
        )

        # Determine status code based on success message content
        if "added new" in success_message:
            status_code = 201  # Created for new request
        else:
            status_code = 200  # OK for a change to an earlier one

        return jsonify(
            {"message": success_message + note, "request_id": request_id}
        ), status_code

    # --- Specific Exception Handling ---
    except InvalidInputError as e:
        log.warning(f"Watch request failed (InvalidInputError): {e}")
        return jsonify({"error": str(e)}), 400
    except TermNotFoundError as e:
        log.warning(f"Watch request failed (TermNotFoundError): {e}")
        return jsonify({"error": str(e)}), 400  # Term ID provided by user was invalid
    except CourseNotFoundError as e:
        log.warning(f"Watch request failed (CourseNotFoundError): {e}")
        return jsonify(
            {"error": str(e)}
        ), 400  # Course code provided by user was invalid for term
    except SectionNotFoundError as e:
        log.warning(f"Watch request failed (SectionNotFoundError): {e}")
        return jsonify(
            {"error": str(e)}
        ), 400  # Section key provided by user was invalid for course/term
    except SeatsAlreadyOpenError as e:
        log.warning(f"Watch request failed (SeatsAlreadyOpenError): {e}")
        return jsonify({"error": str(e)}), 400  # User trying to watch an open section
    except AlreadyPendingError as e:
        log.warning(f"Watch request failed (AlreadyPendingError): {e}")
        response_body = {"error": str(e)}
        if hasattr(e, "request_id") and e.request_id:
            response_body["request_id"] = e.request_id
        return jsonify(response_body), 409  # Conflict
    except DataNotReadyError as e:
        log.warning(f"Watch request failed temporarily (DataNotReadyError): {e}")
        return jsonify(
            {"error": str(e)}
        ), 503  # Service unavailable (server cache not ready)
    except ExternalApiError as e:
        log.error(
            f"Watch request failed due to external API issue (ExternalApiError): {e}",
            exc_info=getattr(e, "original_exception", False),
        )
        # Provide a slightly more user-friendly message for external issues
        return jsonify(
            {
                "error": "Could not complete request due to an issue with the upstream service. Please try again later.",
                "details": str(e),
            }
        ), 503
    except DatabaseError as e:
        log.error(
            f"Watch request failed due to database issue (DatabaseError): {e}",
            exc_info=getattr(e, "original_exception", False),
        )
        return jsonify(
            {"error": "A database error occurred while processing the request."}
        ), 500
    except TimetableCheckerBaseError as e:
        # Catch other custom app errors
        log.error(f"Watch request failed due to application error: {e}", exc_info=True)
        return jsonify(
            {"error": "An application error occurred.", "details": str(e)}
        ), 500
    except Exception:
        # Catch-all for truly unexpected errors
        log.exception(
            "Unexpected error during /watch request processing"
        )  # Use log.exception
        return jsonify({"error": "An unexpected internal error occurred."}), 500


@app.route("/watch/batch", methods=["POST"])
@limiter.limit("10 per hour; 2 per 10 seconds")
@phone_watch_limit
def add_batch_watch_request():
    """
    Endpoint: POST /watch/batch
    Purpose: Creates multiple watch resources in a single transaction. Takes the same
             fields as /watch, but with a list of "section_keys". If a phone number can't
             be on all of them, the request is refused.
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    if not EMAIL_PASSWORD or not EMAIL_SENDER:
        log.error(
            "Attempted to add batch watch request, but email sender/password not configured."
        )
        return jsonify({"error": "Notification system is not configured."}), 503

    if not request.is_json:
        return jsonify({"error": "Invalid request format. JSON payload required."}), 400

    data = request.get_json()
    required_fields = ["term_id", "course_code", "section_keys"]
    missing_fields = [
        field for field in required_fields if field not in data or data[field] is None
    ]
    if missing_fields:
        return jsonify(
            {"error": f"Missing required fields: {', '.join(missing_fields)}"}
        ), 400

    term_id = data.get("term_id")
    course_code = data.get("course_code")
    section_keys = data.get("section_keys")

    if not isinstance(section_keys, list):
        return jsonify({"error": "'section_keys' must be an array of strings."}), 400

    if len(section_keys) == 0:
        return jsonify({"error": "'section_keys' array cannot be empty."}), 400

    if len(section_keys) > 50:
        return jsonify(
            {"error": "Batch payload exceeds the maximum of 50 sections."}
        ), 400

    try:
        email, phone, note = read_contacts(data, active_client.sms)
    except InvalidInputError as e:
        return jsonify({"error": str(e)}), 400
    device, device_note = read_watch_device(data, email, active_client.push)
    note += device_note

    if not isinstance(term_id, str) or not term_id.isdigit():
        return jsonify({"error": "Invalid 'term_id' format."}), 400

    if not isinstance(course_code, str) or not course_code.strip():
        return jsonify({"error": "Invalid 'course_code' format."}), 400

    normalized_course_code = " ".join(course_code.strip().upper().split())

    try:
        messages, request_ids = active_client.add_batch_course_watch_request(
            email=email,
            phone=phone,
            term_id=term_id,
            course_code=normalized_course_code,
            section_keys=[str(k).strip() for k in section_keys],
            device=device,
        )

        return jsonify(
            {
                "message": f"Successfully processed {len(request_ids)} sections.{note}",
                "details": messages,
                "request_ids": request_ids,
            }
        ), 201

    except InvalidInputError as e:
        return jsonify({"error": str(e)}), 400
    except TermNotFoundError as e:
        return jsonify({"error": str(e)}), 400
    except CourseNotFoundError as e:
        return jsonify({"error": str(e)}), 400
    except ExternalApiError as e:
        return jsonify(
            {
                "error": "Could not complete request due to an issue with the upstream service.",
                "details": str(e),
            }
        ), 503
    except DatabaseError:
        return jsonify(
            {"error": "A database error occurred while processing the request."}
        ), 500
    except Exception:
        log.exception("Unexpected error during /watch/batch request processing")
        return jsonify({"error": "An unexpected internal error occurred."}), 500


# --- Endpoint for Log Level (Protected) ---
@app.route("/admin/log/level", methods=["PUT"])
@require_admin_key
@limiter.limit("10 per hour")
def set_log_level():
    """
    Endpoint: PUT /log/level
    Purpose: Dynamically changes the logging level for the application.
             Affects the root logger and all its configured handlers (file, console).
    Security: Protected by ADMIN_API_KEY via Authorization: Bearer or X-Admin-API-Key header.
    Request Body: JSON payload with a single required string field:
        - level (string): The desired logging level name (case-insensitive).
                          Valid values: "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL".
    Responses:
        - 200 OK: {"message": "Log level set to [LEVEL_NAME]"} on success.
        - 400 Bad Request: Invalid JSON, missing 'level' field, or invalid level name provided.
        - 401 Unauthorized: If API key is missing.
        - 403 Forbidden: If API key is invalid.
        - 500 Internal Server Error: If an unexpected error occurs during level setting.
        - 503 Service Unavailable: If ADMIN_API_KEY is not configured on the server.
    Cache: No-store (PUT request, set in add_caching_headers).
    """
    # No need for the placeholder comment anymore, decorator handles auth

    if not request.is_json:
        return jsonify({"error": "Invalid request format. JSON payload required."}), 400

    data = request.get_json()
    if not data or "level" not in data:
        return jsonify({"error": "Missing 'level' field in JSON payload."}), 400

    level_name_input = data["level"]
    if not isinstance(level_name_input, str):
        return jsonify({"error": "'level' field must be a string."}), 400

    level_name_upper = level_name_input.strip().upper()

    # Validate the level name using the recommended dictionary
    # Use logging._nameToLevel which maps level names (e.g., 'INFO') to numbers (e.g., 20)
    if level_name_upper not in logging._nameToLevel:
        # Get valid level names dynamically for the error message
        valid_levels_dict = logging._nameToLevel
        # Sort level names based on their numeric value for a standard order
        valid_level_names_sorted = sorted(
            valid_levels_dict.keys(), key=lambda k: valid_levels_dict[k]
        )

        log.warning(
            f"Invalid log level '{level_name_input}' requested by {request.remote_addr} (authenticated)"
        )  # Added note
        return jsonify(
            {
                "error": f"Invalid log level name: '{level_name_input}'. Valid levels are: {', '.join(valid_level_names_sorted)}"
            }
        ), 400
    else:
        # Get the numeric level directly from the dictionary
        numeric_level = logging._nameToLevel[level_name_upper]

    try:
        # Get the root logger (configured by logging_config.py)
        root_logger = logging.getLogger()

        # Change the level of the root logger itself
        # Use getLevelName() correctly here: numeric level -> string name
        old_root_level_name = logging.getLevelName(root_logger.level)
        root_logger.setLevel(numeric_level)
        log.info(
            f"Root logger level changed from {old_root_level_name} to {level_name_upper}."
        )

        # Change the level of all handlers attached to the root logger
        changed_handlers = []
        for handler in root_logger.handlers:
            # Use getLevelName() correctly here: numeric level -> string name
            old_handler_level_name = logging.getLevelName(handler.level)
            handler.setLevel(numeric_level)
            changed_handlers.append(
                f"{type(handler).__name__} (from {old_handler_level_name} to {level_name_upper})"
            )

        if changed_handlers:
            log.info(f"Handler levels changed: {'; '.join(changed_handlers)}")
        else:
            # This case should ideally not happen if logging_config ran successfully
            log.warning("No handlers found on the root logger to change level for.")

        # Optional: Change specific named loggers if needed (e.g., Werkzeug)
        # werkzeug_logger = logging.getLogger('werkzeug')
        # if werkzeug_logger:
        #     werkzeug_logger.setLevel(numeric_level)
        #     log.info(f"Werkzeug logger level set to {level_name_upper}.")

        # Changed log level from warning to info for successful authorized action
        log.info(
            f"Logging level dynamically changed to {level_name_upper} by authenticated request from {request.remote_addr}"
        )
        return jsonify({"message": f"Log level set to {level_name_upper}"}), 200

    except Exception as e:
        log.error(
            f"Failed to set log level to '{level_name_upper}': {e}", exc_info=True
        )
        return jsonify(
            {"error": "An internal error occurred while setting the log level."}
        ), 500


# --- Course Stats & History Endpoints ---


@app.route("/terms/<string:term_id>/courses/<path:course_code>/stats", methods=["GET"])
@limiter.limit("30 per hour; 10 per minute; 2 per second")
def get_course_stats(term_id, course_code):
    """
    Endpoint: GET /terms/<term_id>/courses/<course_code>/stats
    Purpose: Returns combined course-level request statistics and per-section
             seat history/stats for sections that have snapshot data.
    Query Parameters:
        - hours (int, optional): Lookback window in hours. Default 72, max 168 (7 days).
    Rate Limit: 30 per hour; 10 per minute; 2 per second per IP.
    Responses:
        - 200 OK: { request_stats: {...}, sections: { "<key>": { history: [...], stats: {...} } } }
        - 400 Bad Request: Invalid term_id or course_code format.
        - 404 Not Found: Term or course not found.
        - 503 Service Unavailable: Client not initialized.
    Cache: Public, 2 minutes max-age.
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    if not term_id.isdigit():
        return jsonify({"error": "Invalid term ID format. Must be numeric."}), 400

    if not course_code or not re.match(r"^[A-Za-z0-9 -]+$", course_code.strip()):
        return jsonify({"error": "Invalid course code format."}), 400

    normalized_course_code = " ".join(course_code.strip().upper().split())

    # Validate hours parameter
    hours = request.args.get("hours", 72, type=int)
    hours = max(1, min(hours, 336))  # Clamp to 1-336 (max 2 weeks)

    try:
        # Validate term and course existence
        available_terms = {t["id"] for t in active_client.get_terms()}
        if term_id not in available_terms:
            return jsonify({"error": f"Term ID '{term_id}' not found."}), 404

        courses_in_term = active_client.get_courses(term_id)
        if courses_in_term is None:
            return jsonify(
                {"error": f"Course list for term '{term_id}' not ready."}
            ), 503
        if normalized_course_code not in courses_in_term:
            return jsonify(
                {
                    "error": f"Course '{normalized_course_code}' not found in term '{term_id}'."
                }
            ), 404

        # Get stats from storage
        request_stats = active_client.storage.get_course_request_stats(
            term_id, normalized_course_code
        )
        sections_data = active_client.storage.get_course_sections_with_history(
            term_id, normalized_course_code, hours
        )

        response = jsonify(
            {
                "request_stats": request_stats,
                "sections": sections_data,
                "hours": hours,
            }
        )
        response.headers["Cache-Control"] = "public, max-age=120"
        return response, 200

    except Exception as e:
        log.error(f"Error in course stats endpoint: {e}", exc_info=True)
        return jsonify(
            {"error": "An internal error occurred retrieving course statistics."}
        ), 500


@app.route(
    "/terms/<string:term_id>/courses/<path:course_code>/sections/<string:section_key>/history",
    methods=["GET"],
)
@limiter.limit("60 per hour; 15 per minute; 2 per second")
def get_section_history(term_id, course_code, section_key):
    """
    Endpoint: GET /terms/<term_id>/courses/<course_code>/sections/<section_key>/history
    Purpose: Returns seat availability history and stats for a specific section.
    Query Parameters:
        - hours (int, optional): Lookback window in hours. Default 72, max 168 (7 days).
    Rate Limit: 60 per hour; 15 per minute; 2 per second per IP.
    Responses:
        - 200 OK: { history: [...], stats: {...} }
        - 400 Bad Request: Invalid format.
        - 404 Not Found: Term or course not found.
    Cache: Public, 1 minute max-age.
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    if not term_id.isdigit():
        return jsonify({"error": "Invalid term ID format. Must be numeric."}), 400

    if not course_code or not re.match(r"^[A-Za-z0-9 -]+$", course_code.strip()):
        return jsonify({"error": "Invalid course code format."}), 400

    if not section_key or not section_key.strip():
        return jsonify({"error": "Invalid section key."}), 400

    normalized_course_code = " ".join(course_code.strip().upper().split())
    section_key = section_key.strip()

    hours = request.args.get("hours", 72, type=int)
    hours = max(1, min(hours, 336))

    try:
        history = active_client.storage.get_section_history(
            term_id, normalized_course_code, section_key, hours
        )
        stats = active_client.storage.get_section_stats(
            term_id, normalized_course_code, section_key, hours
        )

        response = jsonify(
            {
                "history": history,
                "stats": stats,
                "hours": hours,
            }
        )
        response.headers["Cache-Control"] = "public, max-age=60"
        return response, 200

    except Exception as e:
        log.error(f"Error in section history endpoint: {e}", exc_info=True)
        return jsonify(
            {"error": "An internal error occurred retrieving section history."}
        ), 500


# --- Authentication & User Management Endpoints ---


@app.route("/auth/status", methods=["GET"])
@require_jwt_auth
def auth_status():
    """Checks if the user is authenticated and returns their email."""
    return jsonify({"email": g.user_email}), 200


def refuse_sign_in_by_phone():
    """
    Answers pages from before January 2027 that are still open. They send "phone" in
    place of "email" to sign in with a code by text. Returns None for any other request.
    """
    if "phone" in request.json and not request.json.get("email"):
        return jsonify(
            {"error": "Sign in with your email. To stop texts, reply STOP to one."}
        ), 400


@app.route("/auth/request", methods=["POST"])
@limiter.limit("5 per hour")
def auth_request():
    """Generates an OTP/Magic Link and emails it to the user."""
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    if not request.is_json:
        return jsonify({"error": "Invalid request format."}), 400

    if refusal := refuse_sign_in_by_phone():
        return refusal

    email = request.json.get("email")
    if not email or not isinstance(email, str):
        log.warning("Auth request failed: Missing or non-string email.")
        return jsonify({"error": "Invalid email address."}), 400
    # Sanitize: strip whitespace and normalize case before validation
    email = email.strip().lower()
    if len(email) > MAX_EMAIL_LENGTH or not is_valid_email(email):
        # Not logged, as it can be a phone number
        log.warning("Auth request failed: Invalid email format or length.")
        return jsonify({"error": "Invalid email address."}), 400

    # Generate 6-char auth code using cryptographically secure randomness
    auth_code = "".join(
        secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6)
    )
    auth_code = f"{auth_code[:3]}-{auth_code[3:]}"

    if active_client.storage.create_auth_token(
        email, auth_code, AUTH_TOKEN_EXPIRY_MINUTES
    ):
        import urllib.parse

        from .email_utils import send_auth_email

        encoded_email = urllib.parse.quote(email)
        magic_link = f"{UNIVERSEATY_URL}/?token={auth_code}&email={encoded_email}"
        # Send email in background to not block response
        threading.Thread(
            target=send_auth_email, args=(email, auth_code, magic_link), daemon=True
        ).start()
        return jsonify({"message": "Auth code sent."}), 200
    return jsonify({"error": "Failed to generate auth token."}), 500


@app.route("/auth/verify", methods=["POST"])
@limiter.limit("10 per hour")
def auth_verify():
    """Verifies the OTP/Magic Link token and sets a JWT cookie."""
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    if not request.is_json:
        return jsonify({"error": "Invalid request format."}), 400

    if refusal := refuse_sign_in_by_phone():
        return refusal

    email = request.json.get("email")
    token = request.json.get("token")

    if (
        not email
        or not token
        or not isinstance(email, str)
        or not isinstance(token, str)
    ):
        return jsonify({"error": "Invalid email or token."}), 400

    # Sanitize inputs: strip whitespace and normalize before verification
    email = email.strip().lower()
    # Normalize token: strip whitespace, uppercase, remove accidental internal spaces
    token = token.strip().upper().replace(" ", "")
    # If user omitted the dash (e.g. pasted 'ABCXYZ' instead of 'ABC-XYZ'), reformat to stored XXX-XXX format
    if len(token) == 6 and re.match(r"^[A-Z0-9]{6}$", token):
        token = f"{token[:3]}-{token[3:]}"
    # Reject tokens that don't match the expected XXX-XXX format
    if not re.match(r"^[A-Z0-9]{3}-[A-Z0-9]{3}$", token):
        log.warning("Auth verify failed: Token format invalid after normalization.")
        return jsonify({"error": "Invalid or expired token."}), 401

    if len(email) > MAX_EMAIL_LENGTH or not email:
        return jsonify({"error": "Invalid email or token."}), 400

    if active_client.storage.verify_auth_token(email, token):
        # Generate JWT
        expires = datetime.now(UTC) + timedelta(hours=JWT_EXPIRY_HOURS)
        jwt_token = jwt.encode(
            {"sub": email, "iat": datetime.now(UTC), "exp": expires},
            JWT_SECRET_KEY,
            algorithm="HS256",
        )
        response = jsonify({"message": "Authenticated successfully."})
        # Set HTTPOnly cookie
        response.set_cookie(
            "session",
            jwt_token,
            httponly=True,
            secure=True,
            samesite="Strict",
            max_age=JWT_EXPIRY_HOURS * 3600,
        )
        return response, 200

    return jsonify({"error": "Invalid or expired token."}), 401


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    """Clears the session cookie."""
    response = jsonify({"message": "Logged out."})
    response.set_cookie(
        "session", "", expires=0, httponly=True, secure=True, samesite="Strict"
    )
    return response, 200


@app.route("/user/watches", methods=["GET"])
@require_jwt_auth
def get_user_watches():
    """Returns all watch requests for the authenticated user."""
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    watches = active_client.storage.get_requests_by_email(g.user_email)
    return jsonify(watches), 200


@app.route("/user/watches/<int:request_id>", methods=["DELETE"])
@require_jwt_auth
def cancel_user_watch(request_id):
    """Cancels a specific watch request if it belongs to the user."""
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    if active_client.storage.cancel_request(g.user_email, request_id):
        return jsonify({"message": "Watch request cancelled."}), 200
    return jsonify({"error": "Failed to cancel request or request not found."}), 404


# --- Seat Alert Status ---


@app.route("/alerts/status", methods=["GET"])
@limiter.limit("60 per minute; 5 per second")
def get_alert_status():
    """
    Returns whether seat alerts are paused because the email sending limit is reached:
    {"paused": true or false}. The providers, counts and limits stay private.
    """
    return jsonify({"paused": are_alerts_paused()}), 200


# --- Text Message Alerts ---


@app.route("/sms", methods=["GET"])
def get_sms_availability():
    """
    Returns whether a new watch can have a phone number, and how many active watches the
    same number can be on: {"available": true or false, "watch_limit": 2}.
    The reason, the balance and the budget stay private.
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client
    sms = active_client.sms
    return jsonify(
        {"available": sms.refusal() is None, "watch_limit": sms.watch_limit}
    ), 200


@app.route("/user/sms", methods=["DELETE"])
@require_jwt_auth
def stop_texts():
    """Deletes the phone number from all of the user's watches, which go on by email."""
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client
    try:
        active_client.storage.remove_phones(g.user_email)
    except DatabaseError:
        return jsonify({"error": "Texts could not be stopped. Try again."}), 500
    return jsonify({"message": "Texts stopped."}), 200


# --- Browser Notifications ---


@app.route("/push", methods=["GET"])
def get_push_key():
    """
    Returns what a browser needs to subscribe to notifications: {"public_key": "..."}, or
    null if they are off.
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client
    return jsonify({"public_key": active_client.push.public_key}), 200


@app.route("/user/push", methods=["POST"])
@limiter.limit("60 per hour; 15 per minute")
@require_jwt_auth
def set_user_push():
    """
    Endpoint: POST /user/push
    Purpose: Turns notifications on this device on or off for all of the user's active
             watches, or only tells which of them have it on.
    Request Body: {"subscription": what PushSubscription.toJSON() returns,
                   "enabled": true or false, or left out to change nothing}
    Response: {"request_ids": [...]}, the active watches that notify this device now.
              Other devices aren't mentioned.
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client
    push = active_client.push
    if not push.public_key:
        return jsonify({"error": "Notifications are not available right now."}), 503

    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    device = read_device(data.get("subscription"))
    enabled = data.get("enabled")
    if not device or enabled not in (True, False, None):
        return jsonify({"error": "This device can't be notified."}), 400
    if enabled and not may_notify(g.user_email, device):
        return jsonify({"error": "Too many changes today. Try again tomorrow."}), 429

    try:
        if enabled:
            request_ids = push.turn_on(g.user_email, device)
        elif enabled is False:
            push.turn_off(g.user_email, device)
            request_ids = []
        else:
            request_ids = push.watches_on(g.user_email, device)
    except sqlite3.Error:
        log.exception("Could not change the notifications of a device.")
        return jsonify({"error": "That didn't work. Try again."}), 500
    return jsonify({"request_ids": request_ids}), 200


@app.route("/push/change", methods=["POST"])
@limiter.limit("30 per hour; 10 per minute")
def change_push_subscription():
    """
    Endpoint: POST /push/change
    Purpose: Moves the notifications of a device to the new subscription that its browser
             made in place of the old one. Only the browser and the server know the old
             endpoint, so it works like a password.
    Request Body: {"old_endpoint": "...", "subscription": {...}}
    Response: The same whether or not the old endpoint was known.
    """
    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    device = read_device(data.get("subscription"))
    old_endpoint = data.get("old_endpoint")
    if not device or not is_allowed_endpoint(old_endpoint):
        return jsonify({"error": "This device can't be notified."}), 400
    try:
        active_client.push.replace_device(old_endpoint, device)
    except sqlite3.Error:
        log.exception("Could not change the subscription of a device.")
        return jsonify({"error": "That didn't work. Try again."}), 500
    return jsonify({"message": "Saved."}), 200


# --- Stop Link (no login) ---


@app.route(STOP_ENDPOINT_PATH, methods=["GET"])
@limiter.limit("60 per hour; 20 per minute")
def open_stop_link():
    """
    Sends anyone who opens the unsubscribe address in a browser to the page that asks
    for confirmation. Changes nothing: mail scanners open links on their own.
    """
    return redirect(stop_page_url(request.args.get("token", "")))


# Mail providers send one-click requests for many people from a few addresses of their
# own, so this limit is looser than the one for login.
@app.route(STOP_ENDPOINT_PATH, methods=["POST"])
@limiter.limit("120 per hour; 30 per minute; 5 per second")
def stop_alerts():
    """
    Endpoint: POST /alerts/stop
    Purpose: Cancels all pending watches for the address a stop token was made for.
             Used by the site's stop page (JSON body) and by mail providers' one-click
             unsubscribe (RFC 8058: token in the query string, form body).
    Responses:
        - 200 OK: Nothing is pending for the address any more. The answer is the same
                  whether or not it had any watches, so it can't be used to find out.
        - 400 Bad Request / 410 Gone: The token is invalid / expired.
    """
    token = request.args.get("token")
    if not token and request.is_json:
        data = request.get_json(silent=True)
        token = data.get("token") if isinstance(data, dict) else None
    if not token or not isinstance(token, str):
        return jsonify({"error": "This link is not valid."}), 400

    try:
        target_id = verify_stop_token(token)
    except StopTokenExpiredError:
        return jsonify({"error": "This link has expired."}), 410
    except StopTokenInvalidError:
        return jsonify({"error": "This link is not valid."}), 400

    active_client = get_client_or_abort()
    if isinstance(active_client, tuple):
        return active_client

    try:
        stopped = active_client.storage.stop_pending_watches(
            lambda email: secrets.compare_digest(address_id(email), target_id)
        )
    except DatabaseError:
        return jsonify({"error": "Your alerts could not be stopped. Try again."}), 500

    log.info(f"Stop link used: {stopped} pending watches cancelled.")
    return jsonify({"message": "Alerts stopped."}), 200


# --- Error Handlers ---
"""
Defines custom error handlers for common HTTP status codes and generic exceptions.
These handlers ensure that errors are caught and returned to the client in a
consistent JSON format, rather than default HTML error pages. They also help
in logging errors appropriately on the server side. Caching headers for errors
are set in the `add_caching_headers` handler.
"""


@app.errorhandler(400)
def handle_bad_request(error):
    """Handles 400 Bad Request errors, returning specific JSON if provided, else generic."""
    response = getattr(error, "response", None)
    # Check if the response from a view function (like jsonify({...}), 400) is already a Flask response object
    if isinstance(response, app.response_class):
        return response  # Pass through the already formatted JSON response
    # Otherwise, create a generic one based on the error description
    description = getattr(error, "description", "Bad Request")
    log.warning(f"Returning 400 Bad Request: {description}")
    return jsonify(error=description), 400


@app.errorhandler(401)
def handle_unauthorized(error):
    """Handles 401 Unauthorized errors, typically from missing auth."""
    response = getattr(error, "response", None)
    if isinstance(response, app.response_class):
        return response
    description = getattr(error, "description", "Unauthorized")
    log.warning(f"Returning 401 Unauthorized for {request.path}: {description}")
    return jsonify(error=description), 401


@app.errorhandler(403)
def handle_forbidden(error):
    """Handles 403 Forbidden errors, typically from invalid auth."""
    response = getattr(error, "response", None)
    if isinstance(response, app.response_class):
        return response
    description = getattr(error, "description", "Forbidden")
    log.warning(f"Returning 403 Forbidden for {request.path}: {description}")
    return jsonify(error=description), 403


@app.errorhandler(404)
def handle_not_found(error):
    """Handles 404 Not Found errors, returning specific JSON if provided, else generic."""
    response = getattr(error, "response", None)
    if isinstance(response, app.response_class):
        return response
    description = getattr(error, "description", "The requested resource was not found.")
    remote_addr = request.remote_addr if request else "Unknown IP"
    log.warning(
        f"Returning 404 Not Found for {request.path} from {remote_addr}: {description}"
    )
    return jsonify(error=description), 404


@app.errorhandler(405)
def handle_method_not_allowed(error):
    """Handles 405 Method Not Allowed errors, indicating allowed methods if available."""
    # Flask automatically sets the 'Allow' header on the response object in the error
    response = getattr(error, "response", None)
    allowed_methods = response.headers.get("Allow") if response else None
    message = "Method Not Allowed." + (
        f" Allowed methods: {allowed_methods}" if allowed_methods else ""
    )
    log.warning(f"Returning 405 Method Not Allowed for {request.method} {request.path}")
    return jsonify(error=message), 405


@app.errorhandler(409)
def handle_conflict(error):
    """Handles 409 Conflict errors, returning specific JSON if provided, else generic."""
    response = getattr(error, "response", None)
    if isinstance(response, app.response_class):
        return response  # Pass through potentially more detailed JSON from view
    description = getattr(error, "description", "Conflict")
    log.warning(f"Returning 409 Conflict for {request.path}: {description}")
    # Check if description is already a dict (e.g., from abort(409, description={...}))
    if isinstance(description, dict):
        return jsonify(description), 409
    return jsonify(error=description), 409


@app.errorhandler(429)
def handle_rate_limit(error):
    """Handles 429 Too Many Requests errors from Flask-Limiter."""
    log.warning(
        f"Rate limit exceeded for {request.remote_addr} ({request.path}): {error.description}"
    )
    return jsonify(error=f"Rate limit exceeded: {error.description}"), 429


@app.errorhandler(500)
def handle_internal_server_error(error):
    """Handles 500 Internal Server Error, logging the error and returning a generic message."""
    # Note: The actual exception might be logged by @app.teardown_request as well.
    # This ensures a generic JSON response is sent.
    log.error(
        f"Returning 500 Internal Server Error for {request.path}: {error}",
        exc_info=True,
    )  # Ensure traceback is logged here too
    return jsonify(
        error="An unexpected internal error occurred. Please try again later."
    ), 500


@app.errorhandler(503)
def handle_service_unavailable(error):
    """Handles 503 Service Unavailable errors, returning specific JSON if provided, else generic."""
    response = getattr(error, "response", None)
    if isinstance(response, app.response_class):
        return response  # Pass through potentially more detailed JSON from view
    description = getattr(
        error,
        "description",
        "The service is temporarily unavailable. Please try again later.",
    )
    log.error(f"Returning 503 Service Unavailable for {request.path}: {description}")
    # Check if description is already a dict
    if isinstance(description, dict):
        return jsonify(description), 503
    return jsonify(error=description), 503


# Catch-all handler for any otherwise unhandled exceptions
@app.errorhandler(Exception)
def handle_generic_exception(e):
    """Generic handler for any uncaught exceptions, logs error and returns 500."""
    # This might catch exceptions before specific error handlers if they are more general.
    # Check if it's a werkzeug HTTP exception, which might have already been handled
    # or should be handled by a more specific handler.
    from werkzeug.exceptions import HTTPException

    if isinstance(e, HTTPException):
        # If it's an HTTP exception we haven't explicitly handled (like 401/403 now handled above, or others),
        # re-raise it so Flask can use its default handler or the most specific matching handler.
        raise e

    # Log any non-HTTP exception that reached here as critical
    log.critical(
        f"Unhandled Exception caught by generic handler for {request.path}: {e}",
        exc_info=True,
    )  # Log as critical
    return jsonify(error="An unexpected error occurred."), 500


# --- Run the App ---
"""
Main execution block (`if __name__ == '__main__':`).
Checks if the `McMasterTimetableClient` initialized successfully. If not, logs a
critical error but still proceeds to start the server (allowing health checks, etc.,
though most functionality will be degraded).
Starts the Flask development server. For production deployments, a proper WSGI server
like Gunicorn or uWSGI should be used instead of `app.run()`.
"""
if __name__ == "__main__":
    if client is None:
        log.critical(
            "Flask app starting, BUT McMasterTimetableClient FAILED to initialize. API functionality will be severely limited."
        )
        # The server will start, but endpoints relying on the client will return 503.

    log.info("Starting Flask development server on host 0.0.0.0, port 5000...")
    # Note: debug=False is recommended for production. Use WSGI server (Gunicorn/uWSGI) in production.
    # Example using waitress (as per systemd file): waitress-serve --host 0.0.0.0 --port 5000 timetable_checker:app
    # Example using Gunicorn: gunicorn --chdir src -w 4 -b 0.0.0.0:5000 timetable_checker:app
    try:
        # This direct app.run() is generally only for local development testing
        app.run(host="0.0.0.0", port=5000, debug=False)
    except Exception as e:
        log.critical(f"Flask server failed to start or crashed: {e}", exc_info=True)
    finally:
        log.info("Flask application shutdown.")
