# src/timetable_checker/timetable_client.py

import concurrent.futures
import contextlib
import copy
import itertools
import json
import logging
import math
import queue
import random
import re
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import requests

from . import alert_links, email_utils

# Config and Utils
from .config import (
    BASE_URL_MYTIMETABLE,
    DATABASE_PATH,
    DEFAULT_CHECK_INTERVAL_SECONDS,
    DEFAULT_UPDATE_INTERVAL_SECONDS,
    EMAIL_WORKER_THREADS,
    FETCH_DETAILS_GROUP_SIZE,
    FETCH_DETAILS_TIMEOUT_SECONDS,
    NOTIFY_BACKOFF_BASE_SECONDS,
    NOTIFY_BACKOFF_MAX_SECONDS,
    NOTIFY_MAX_ATTEMPTS,
)

# Import custom exceptions
from .exceptions import (
    AlreadyPendingError,
    CourseNotFoundError,
    DatabaseError,
    DataNotReadyError,
    EmailRecipientInvalidError,
    ExternalApiError,
    InvalidInputError,
    SeatsAlreadyOpenError,
    SectionNotFoundError,
    TermFinishedError,
    TermNotFoundError,
)
from .phone_numbers import describe_contacts
from .push_alerts import PushAlerts, PushBatch
from .request_storage import RequestStorage
from .sms_alerts import SmsAlerts
from .terms import is_term_finished
from .timetable_fetcher import (
    SectionInfo,
    TermbundleData,
    TermInfo,
    TimetableFetcher,
)
from .web_push import PushDevice

log = logging.getLogger(__name__)

# The seat check gives up for the rest of the cycle after this many failed fetches in a row
MAX_FAILED_GROUPS_IN_A_ROW = 3


def _format_timeblocks_for_email(timeblocks: list[dict[str, Any]] | None) -> str | None:
    """
    Format timeblocks into a human-readable schedule string for email. Days with the same
    times share them, for example "Mon, Wed 08:30–09:20; Thu 10:30–11:20".
    """
    if not timeblocks:
        return None
    grouped: dict[str, list[str]] = {}
    for tb in timeblocks:
        day_name = tb.get("day_name", "")
        start = tb.get("start", "")
        end = tb.get("end", "")
        if not day_name or not start or not end:
            continue
        if day_name not in grouped:
            grouped[day_name] = []
        time_range = f"{start}\u2013{end}"
        if time_range not in grouped[day_name]:
            grouped[day_name].append(time_range)
    if not grouped:
        return None
    days_by_times: dict[str, list[str]] = {}
    for day, times in grouped.items():
        days_by_times.setdefault(", ".join(times), []).append(day)
    return "; ".join(
        f"{', '.join(days)} {times}" for times, days in days_by_times.items()
    )


class _TextAlert:
    """
    What to text one number in one check cycle. It is handed over once nothing can be
    added to it: when the cycle has no more watches with the number and every email it
    follows is finished.
    """

    def __init__(self, phone: str, send: Callable[[str, list[dict[str, Any]]], None]):
        self.phone = phone
        self._send = send
        self._openings: list[dict[str, Any]] = []
        self._unfinished = 1  # the cycle itself
        self._lock = threading.Lock()

    def wait_for_email(self):
        with self._lock:
            self._unfinished += 1

    def finish(self, openings: list[dict[str, Any]]):
        """Ends the wait for an email, or for the cycle, and adds what it leads to."""
        with self._lock:
            self._openings += openings
            self._unfinished -= 1
            is_ready = not self._unfinished and self._openings
        if is_ready:
            self._send(self.phone, self._openings)


class _AlertBatch:
    """
    Collects the openings found in one check cycle and hands them over as one alert per
    email address and one text per number.

    Groups of courses are fetched one after another, so an alert is handed over as soon
    as no later group in the cycle has a watch for its address, rather than at the end
    of the cycle.
    """

    def __init__(
        self,
        requests_by_group: list[list[dict[str, Any]]],
        queue_alert: Callable[
            [str, list[dict[str, Any]], dict[int, _TextAlert]], set[int]
        ],
        send_text: Callable[[str, list[dict[str, Any]]], None],
    ):
        """
        Args:
            requests_by_group: The pending requests of each group, in the order the
                               groups will be checked.
            queue_alert: Queues one email, with the text that follows it for each
                         request ID, and returns the request IDs it took care of.
            send_text: Queues one text.
        """
        self._last_group_index: dict[str | None, int] = {}
        for index, requests_in_group in enumerate(requests_by_group):
            for request in requests_in_group:
                self._last_group_index[request["email"]] = index
                self._last_group_index[request["phone"]] = index
        for request in itertools.chain.from_iterable(requests_by_group):
            if request["email"] and request["phone"]:
                self._last_group_index[request["phone"]] = max(
                    self._last_group_index[request["phone"]],
                    self._last_group_index[request["email"]],
                )
        self._queue_alert = queue_alert
        self._send_text = send_text
        self._openings: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._text_only: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._texts: dict[str, _TextAlert] = {}
        self._texts_by_id: dict[int, _TextAlert] = {}
        self.queued_ids: set[int] = set()

    def add(self, email: str | None, phone: str | None, opening: dict[str, Any]):
        """Needs an email address, a number or both. The alert is for what is given."""
        if phone:
            text = self._texts.setdefault(phone, _TextAlert(phone, self._send_text))
            self._texts_by_id[opening["request_id"]] = text
        if email:
            self._openings[email].append(opening)
        else:
            self._text_only[phone].append(opening)

    def send_ready(self, next_group_index: float):
        """Hands over the alerts that the remaining groups can't add anything to."""
        for email in list(self._openings):
            if self._last_group_index[email] < next_group_index:
                self.queued_ids |= self._queue_alert(
                    email, self._openings.pop(email), self._texts_by_id
                )
        for phone in list(self._texts):
            if self._last_group_index[phone] < next_group_index:
                self._texts.pop(phone).finish(self._text_only.pop(phone, []))

    def close(self):
        """Hands over everything that is left."""
        self.send_ready(math.inf)


# --- McMaster Timetable Orchestrator Client Class ---
class McMasterTimetableClient:
    """
    Orchestrates interaction with the McMaster MyTimetable service and watch requests.

    Manages data caches (terms, courses), uses TimetableFetcher for data fetching,
    RequestStorage for database interaction, and background threads for
    periodic tasks. This is the main application-level client.
    """

    # Use defaults imported from config
    def __init__(
        self,
        base_url: str = BASE_URL_MYTIMETABLE,
        db_path: str = DATABASE_PATH,
        update_interval: int = DEFAULT_UPDATE_INTERVAL_SECONDS,
        check_interval: int = DEFAULT_CHECK_INTERVAL_SECONDS,
    ):
        """
        Initializes the client and its components (data fetcher, storage).

        Sets up internal data caches and starts background threads.

        Args:
            base_url: The base URL for the MyTimetable website.
            db_path: The file path for the SQLite database.
            update_interval: How often (in seconds) to refresh term/course lists.
            check_interval: How often (in seconds) to check watched courses for openings.
        """
        self.base_url = base_url
        self.db_path = db_path

        # Initialize sub-components
        self.fetcher = TimetableFetcher(base_url=self.base_url)
        self.storage = RequestStorage(db_path=self.db_path)
        self.sms = SmsAlerts(db_path=self.db_path)
        self.push = PushAlerts(db_path=self.db_path)

        # Internal data caches (managed by this orchestrator)
        self.terms: list[TermInfo] = []
        self.terms_lock = threading.Lock()  # Lock for accessing/modifying terms list
        self.courses: dict[str, list[str]] = {}  # Maps term_id to list of course codes
        self.courses_lock = (
            threading.Lock()
        )  # Lock for accessing/modifying courses dict

        # Termbundle label cache (academic groups, course attrs, holidays)
        self.termbundle: TermbundleData = TermbundleData(
            academic_groups={}, course_attributes={}, holiday_schedules={}
        )
        self.termbundle_lock = threading.Lock()

        # Notification queue + worker control
        self.notification_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.num_worker_threads = EMAIL_WORKER_THREADS
        self._worker_threads: list[threading.Thread] = []
        # Tracks request IDs that are currently queued or being sent, so a request
        # already in flight from a previous cycle isn't queued a second time.
        self._in_flight_req_ids: set[int] = set()
        self._in_flight_lock = threading.Lock()

        self.update_thread: threading.Thread | None = None
        self.check_thread: threading.Thread | None = None

        self.shutdown_event = threading.Event()  # Added for graceful shutdown

        self.consecutive_empty_cycles = (
            0  # counts consecutive cycles where no useful data was returned
        )
        self._check_cycle_count = 0  # decides which term a check cycle starts with
        self._last_cleanup_time = time.time()  # Track last snapshot cleanup time

        self._initialize()
        # Start background tasks after the initial data load
        self.start_periodic_tasks(update_interval, check_interval)
        log.info(
            "McMasterTimetableClient initialization complete. Background tasks scheduled."
        )

    def _initialize(self):
        """
        Performs initial setup tasks: database check, initial data fetch.
        """
        log.info("Initializing client: DB check, initial data fetch...")
        if not self.storage.check_connection():
            log.critical(
                "Initial database connection check failed. Application may not function correctly."
            )
            # Decide if you want to raise an exception or exit here

        log.info("Fetching initial terms...")
        start_time = time.time()
        # Use the fetcher to fetch, then populate internal cache
        try:
            fetched_terms = self.fetcher.fetch_terms()
            with self.terms_lock:
                self.terms = fetched_terms
            log.info(
                f"Found {len(self.terms)} terms. (Took {time.time() - start_time:.2f}s)"
            )
        except Exception:
            log.exception("Failed to fetch initial terms during initialization.")
            # Allow to continue, but terms list will be empty

        log.info(
            "Fetching initial course lists for all terms (this may take a moment)..."
        )
        start_time = time.time()
        # Fetch courses term by term using the fetcher
        fetched_courses: dict[str, list[str]] = {}
        with self.terms_lock:
            terms_to_fetch = self.terms.copy()  # Work on a copy

        for term in terms_to_fetch:
            term_id = term["id"]
            try:
                courses_list = self.fetcher.fetch_courses_for_term(term_id)
                fetched_courses[term_id] = courses_list
                # Small delay between terms to avoid hammering the server too hard on startup
                time.sleep(0.2)
            except Exception as e:
                log.error(
                    f"Error fetching courses for term {term_id} during initialization: {e}"
                )
                # Continue to the next term

        # Populate internal courses cache
        with self.courses_lock:
            self.courses = fetched_courses

        total_courses = sum(len(v) for v in self.courses.values())
        log.info(
            f"Finished fetching initial courses for {len(self.courses)} terms. Total unique courses: {total_courses}. (Took {time.time() - start_time:.2f}s)"
        )

        # Fetch termbundle labels
        log.info(
            "Fetching termbundle for academic groups, course attributes, holidays..."
        )
        try:
            tb = self.fetcher.fetch_termbundle()
            with self.termbundle_lock:
                self.termbundle = tb
            log.info(
                f"Termbundle loaded: {len(tb['academic_groups'])} academic groups, "
                f"{len(tb['course_attributes'])} course attributes, "
                f"{len(tb['holiday_schedules'])} holiday schedules."
            )
        except Exception:
            log.exception("Failed to fetch termbundle during initialization.")

    def get_terms(self) -> list[TermInfo]:
        """Returns a thread-safe copy of the currently known list of terms from cache."""
        with self.terms_lock:
            return self.terms.copy()

    def get_courses(
        self, term_id: str | None = None
    ) -> list[str] | dict[str, list[str]]:
        """
        Returns a thread-safe copy of the course lists from cache.

        Args:
            term_id: If provided, returns the list of courses for that specific term.
                     Otherwise, returns a dictionary mapping all known term IDs to their course lists.

        Returns:
            A list of course codes or a dictionary of term IDs to course code lists.
            Returns an empty list or dictionary if data is not available. Returns None if term_id specified but not found.
        """
        with self.courses_lock:
            if term_id:
                # Return None if term_id is not a key, vs empty list if key exists but list is empty
                return (
                    self.courses.get(term_id, []).copy()
                    if term_id in self.courses
                    else None
                )
            else:
                # Return a deep copy of the dictionary
                return {k: v.copy() for k, v in self.courses.items()}

    def get_termbundle(self) -> TermbundleData:
        """Returns a thread-safe copy of the current termbundle label cache."""
        with self.termbundle_lock:
            return copy.deepcopy(self.termbundle)  # type: ignore[return-value]

    def _require_watchable_term(self, term_id: str):
        """Raises an error if the term is unknown or finished."""
        term = next((t for t in self.get_terms() if t["id"] == term_id), None)
        if term is None:
            log.warning(
                f"Watch request failed: Term ID '{term_id}' not found in cache."
            )
            raise TermNotFoundError(term_id)
        if is_term_finished(term["name"]):
            log.warning(f"Watch request failed: Term '{term['name']}' is finished.")
            raise TermFinishedError(term["name"])

    def _finished_term_ids(self) -> set[str]:
        return {t["id"] for t in self.get_terms() if is_term_finished(t["name"])}

    def _require_email(self, email: str):
        if not re.match(r"[^@]+@[^@]+\.[^@]+", email):
            log.warning("Watch request failed validation: bad or missing email.")
            raise InvalidInputError("Invalid email format provided.")

    def add_course_watch_request(
        self,
        email: str,
        term_id: str,
        course_code: str,
        section_key: str,
        phone: str | None = None,
        device: PushDevice | None = None,
    ) -> tuple[str, int]:
        """
        Validates and adds/updates a request to watch a specific course section.

        Performs validation using cached data and live API calls, then uses storage
        to save the request.

        Args:
            email: The user's email address for notifications.
            term_id: The term ID containing the course.
            course_code: The course code (e.g., "COMPSCI 1JC3").
            section_key: The unique identifier for the specific section (e.g., "LEC_12345_C01").
            phone: A number to text too, as normalize_canadian_number returns it.
            device: The device that the watch is added on, to notify it too.

        Returns:
            A tuple: (str message, int request_id) indicating successful outcome.

        Raises:
            InvalidInputError: If email format is invalid.
            TermNotFoundError: If term_id is not found in cached terms.
            TermFinishedError: If the term is over.
            DataNotReadyError: If course list for the term hasn't been loaded yet.
            CourseNotFoundError: If course_code is not found in the specified term's cached courses.
            ExternalApiError: If fetching live course details fails.
            SectionNotFoundError: If the section_key is not found in the live details.
            SeatsAlreadyOpenError: If the target section already has open seats.
            AlreadyPendingError: If storage indicates an existing pending request.
            DatabaseError: If storage interaction fails.
            TimetableCheckerBaseError: For other unexpected errors during the process.
        """
        log.info(
            f"Processing watch request: For={describe_contacts(email, phone)}, Term={term_id}, Course={course_code}, SectionKey={section_key}"
        )

        # --- Basic Input Validation ---
        self._require_email(email)

        # --- Validation using internal caches ---
        self._require_watchable_term(term_id)

        with self.courses_lock:
            term_courses = self.courses.get(term_id)
            if term_courses is None:  # Check if key exists at all
                msg = f"Course list for term '{term_id}' not loaded yet or term is invalid."
                log.warning(f"Watch request failed: {msg}")
                raise DataNotReadyError(
                    f"Course list for term '{term_id}'"
                )  # Raise specific exception
            if course_code not in term_courses:
                log.warning(
                    f"Watch request failed: Course code '{course_code}' not found in term '{term_id}' cache."
                )
                raise CourseNotFoundError(
                    course_code, term_id
                )  # Raise specific exception

        # --- Validation requiring live API data ---
        log.info(
            f"Fetching live details for validation: Term={term_id}, Course={course_code}"
        )
        details: dict[str, dict[str, list[SectionInfo]]] = {}
        try:
            # Fetcher might return empty dict or raise its own errors (like requests.RequestException)
            details = self.fetcher.fetch_course_details(term_id, [course_code])
        except requests.exceptions.RequestException as req_err:
            msg = f"Network error fetching live details for {course_code} (Term {term_id}): {req_err}"
            log.error(msg)
            raise ExternalApiError(msg, original_exception=req_err) from req_err
        except Exception as fetch_err:  # Catch other potential fetcher errors
            msg = f"Unexpected error fetching live details for {course_code} (Term {term_id}): {fetch_err}"
            log.error(msg, exc_info=True)
            raise ExternalApiError(msg, original_exception=fetch_err) from fetch_err

        target_section: SectionInfo | None = None
        section_display_name = "Unknown Section"  # Default for DB storage

        # Check if details were retrieved and the course key exists
        if not details or course_code not in details or not details[course_code]:
            # This case means the fetcher succeeded (no exception) but returned no data for this course
            msg = f"Could not retrieve live details for course '{course_code}' in term '{term_id}'. It might not be offered currently."
            log.warning(f"Watch request failed: {msg}")
            # Treat as if the course wasn't found at this moment, though it was in cache. Could be temporary.
            # Using ExternalApiError implies a temporary issue with the source.
            raise ExternalApiError(msg)

        # Find the specific section using its unique key in the fetched details
        course_details = details[course_code]
        for block_type, sections_list in course_details.items():
            for section in sections_list:
                if section["key"] == section_key:
                    target_section = section
                    section_display_name = (
                        f"{block_type} {section['section']}"  # e.g., LEC C01
                    )
                    break
            if target_section:
                break

        if target_section is None:
            log.warning(
                f"Watch request failed: Section key '{section_key}' not found in live details for '{course_code}' in term '{term_id}'."
            )
            raise SectionNotFoundError(
                section_key, course_code, term_id
            )  # Raise specific exception

        # Check if the section is already open
        if target_section["open_seats"] > 0:
            log.warning(
                f"Watch request failed: Section {section_display_name} for {course_code} already has {target_section['open_seats']} open seats."
            )
            raise SeatsAlreadyOpenError(
                course_code, section_display_name, target_section["open_seats"]
            )  # Raise specific exception

        # --- Save or Update Request via Storage ---
        # Storage now raises exceptions on failure or returns (message, id) on success
        log.info("Validation successful. Calling storage add_or_update_request.")
        try:
            # add_or_update_request now returns (message, request_id) on success
            # or raises AlreadyPendingError / DatabaseError
            success_message, request_id = self.storage.add_or_update_request(
                email=email,
                term_id=term_id,
                course_code=course_code,
                section_key=section_key,
                section_display=section_display_name,
                phone=phone,
                phone_limit=self.sms.watch_limit,
                finished_term_ids=self._finished_term_ids(),
                device=device,
            )
            log.info(
                f"Request processed successfully by storage. Message: '{success_message}', ID: {request_id}"
            )
            return success_message, request_id  # Return the success tuple

        except (AlreadyPendingError, DatabaseError, InvalidInputError) as db_err:
            # Log is done inside storage, just re-raise
            log.warning(
                f"Watch request failed due to storage error: {type(db_err).__name__}"
            )
            raise db_err  # Re-raise the specific error from storage
        except Exception as unexpected_err:
            # Catch any other unexpected errors during storage interaction
            log.exception(
                "Unexpected error during storage interaction for watch request."
            )
            raise DatabaseError(
                "An unexpected error occurred interacting with storage.",
                original_exception=unexpected_err,
            ) from unexpected_err

    def add_batch_course_watch_request(
        self,
        email: str,
        term_id: str,
        course_code: str,
        section_keys: list[str],
        phone: str | None = None,
        device: PushDevice | None = None,
    ) -> tuple[list[str], list[int]]:
        """
        Validates and adds/updates multiple watch requests for a course.
        """
        log.info(
            f"Processing batch watch request: For={describe_contacts(email, phone)}, Term={term_id}, Course={course_code}, Sections={len(section_keys)}"
        )

        # --- Basic Input Validation ---
        self._require_email(email)

        if not section_keys:
            raise InvalidInputError("No section keys provided.")

        # --- Validation using internal caches ---
        self._require_watchable_term(term_id)

        with self.courses_lock:
            term_courses = self.courses.get(term_id)
            if term_courses is None:
                raise DataNotReadyError(f"Course list for term '{term_id}'")
            if course_code not in term_courses:
                raise CourseNotFoundError(course_code, term_id)

        # --- Validation requiring live API data ---
        log.info(
            f"Fetching live details for batch validation: Term={term_id}, Course={course_code}"
        )
        details: dict[str, dict[str, list[SectionInfo]]] = {}
        try:
            details = self.fetcher.fetch_course_details(term_id, [course_code])
        except requests.exceptions.RequestException as req_err:
            msg = f"Network error fetching live details for batch {course_code} (Term {term_id}): {req_err}"
            raise ExternalApiError(msg, original_exception=req_err) from req_err
        except Exception as fetch_err:
            msg = f"Unexpected error fetching live details for batch {course_code} (Term {term_id}): {fetch_err}"
            raise ExternalApiError(msg, original_exception=fetch_err) from fetch_err

        if not details or course_code not in details or not details[course_code]:
            msg = f"Could not retrieve live details for course '{course_code}'. It might not be offered currently."
            raise ExternalApiError(msg)

        course_details = details[course_code]

        # Flatten available sections into a map of key -> (section_display, open_seats)
        available_sections_map = {}
        for block_type, sections_list in course_details.items():
            for section in sections_list:
                display = f"{block_type} {section['section']}"
                available_sections_map[section["key"]] = (
                    display,
                    section["open_seats"],
                )

        valid_sections_to_add = []
        for key in section_keys:
            if key not in available_sections_map:
                log.warning(f"Batch watch skipping: Section {key} not found.")
                continue

            display, open_seats = available_sections_map[key]
            if open_seats > 0:
                log.warning(
                    f"Batch watch skipping: Section {display} already has {open_seats} open seats."
                )
                continue

            valid_sections_to_add.append(
                {"section_key": key, "section_display": display}
            )

        if not valid_sections_to_add:
            raise InvalidInputError(
                "No valid closed sections were found to watch among the requested keys."
            )

        # --- Save or Update Request via Storage ---
        log.info(
            f"Validation successful. Submitting {len(valid_sections_to_add)} sections to storage batch_add."
        )
        return self.storage.add_or_update_batch_requests(
            email=email,
            term_id=term_id,
            course_code=course_code,
            sections_data=valid_sections_to_add,
            phone=phone,
            phone_limit=self.sms.watch_limit,
            finished_term_ids=self._finished_term_ids(),
            device=device,
        )

    def _check_watched_courses(self):
        """
        Checks all pending watch requests using the data fetcher and updates storage.
        Called by the background check loop.

        Each term's courses are fetched in groups, one request at a time, and each
        group's result is processed before the next one is fetched. A failed group is
        not retried until the next cycle, and only its own courses miss this one. After
        MAX_FAILED_GROUPS_IN_A_ROW failures the rest of the cycle is skipped.

        - Leaves out finished terms. Their requests stay exactly as they are.
        - Marks requests as ERROR if their term is no longer in the system's cache.
        - Keeps requests PENDING if their course is missing from a successful fetch.
        - Marks requests as ERROR if their specific section is missing from a found course.
        - Marks requests as ERROR if the email recipient is permanently invalid.
        - Keeps requests with only a number PENDING while texts can't be sent.
        - Leaves requests PENDING if their group failed or was skipped.
        """
        log.info("Starting periodic check for watched courses...")
        pending_requests = []
        try:
            pending_requests = self.storage.get_pending_requests()
            tracked_courses = self.storage.get_actively_tracked_courses(days=14)
        except Exception:
            log.exception(
                "Failed to retrieve pending requests or tracked courses from storage during check."
            )
            return

        finished_term_ids = self._finished_term_ids()
        pending_count = len(pending_requests)
        pending_requests = [
            req for req in pending_requests if req["term_id"] not in finished_term_ids
        ]
        tracked_courses = [
            tc for tc in tracked_courses if tc["term_id"] not in finished_term_ids
        ]
        if skipped := pending_count - len(pending_requests):
            log.info(f"Skipped {skipped} watches because their term is finished.")

        if not pending_requests and not tracked_courses:
            log.info("No pending course watch requests or tracked courses found.")
            return

        log.info(
            f"Found {len(pending_requests)} pending watch requests and {len(tracked_courses)} actively tracked courses to check."
        )

        # Group requests by term
        requests_by_term: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for req in pending_requests:
            requests_by_term[req["term_id"]].append(req)

        # Track courses to fetch by term
        courses_to_fetch_by_term: dict[str, set] = defaultdict(set)
        for req in pending_requests:
            courses_to_fetch_by_term[req["term_id"]].add(req["course_code"])
        for tc in tracked_courses:
            courses_to_fetch_by_term[tc["term_id"]].add(tc["course_code"])

        # --- VARIABLES FOR TRACKING STATUS ---
        error_ids: list[int] = []
        all_pending_ids_this_cycle = [
            req["id"] for req in pending_requests if isinstance(req.get("id"), int)
        ]

        terms_list = self.get_terms()
        if not terms_list:
            log.warning("No terms found in internal cache. Skipping watch check cycle.")
            return

        current_cached_terms_map: dict[str, TermInfo] = {
            term["id"]: term for term in self.get_terms()
        }
        data_found_in_cycle = False

        # --- Split the courses into groups, one request each ---
        # A different term goes first each cycle, and the groups are put together anew, so
        # that stopping early or one slow course doesn't always affect the same watches.
        term_ids = list(courses_to_fetch_by_term)
        first = self._check_cycle_count % len(term_ids)
        self._check_cycle_count += 1
        groups: list[tuple[str, list[str]]] = []
        for term_id in term_ids[first:] + term_ids[:first]:
            # CHECK 1: Term validity
            if term_id not in current_cached_terms_map:
                log.warning(
                    f"Term ID '{term_id}' no longer found. Marking requests as error."
                )
                for req in requests_by_term.get(term_id, []):
                    if isinstance(req.get("id"), int):
                        error_ids.append(req["id"])
                continue

            course_codes = list(courses_to_fetch_by_term[term_id])
            random.shuffle(course_codes)
            groups += [
                (term_id, course_codes[i : i + FETCH_DETAILS_GROUP_SIZE])
                for i in range(0, len(course_codes), FETCH_DETAILS_GROUP_SIZE)
            ]

        requests_by_group = [
            [
                req
                for req in requests_by_term.get(term_id, [])
                if req["course_code"] in course_codes
            ]
            for term_id, course_codes in groups
        ]
        fetch_start_time = time.monotonic()
        fetched_groups = failed_groups = failed_in_a_row = covered_courses = 0

        alerts = _AlertBatch(requests_by_group, self._queue_alert, self.sms.alert)
        pushes = PushBatch(requests_by_group, self.push.waiting(), self.push.alert)
        # closing() queues the remaining alerts even if something below raises
        with (
            contextlib.closing(alerts),
            contextlib.closing(pushes),
            concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="DetailFetcher"
            ) as executor,
        ):
            for group_index, (term_id, course_codes) in enumerate(groups):
                if failed_in_a_row >= MAX_FAILED_GROUPS_IN_A_ROW:
                    log.warning(
                        f"{failed_in_a_row} groups failed in a row. "
                        "Leaving the rest for the next check."
                    )
                    break

                # Don't make finished alerts wait for this group's fetch
                alerts.send_ready(group_index)
                pushes.send_ready(group_index)

                group_details: dict[str, dict[str, list[SectionInfo]]] = {}
                fetch_successful = False

                future = executor.submit(
                    self.fetcher.fetch_course_details,
                    term_id,
                    course_codes,
                    timeout=FETCH_DETAILS_TIMEOUT_SECONDS,
                )

                try:
                    group_details = future.result()

                    # Check if data is useful
                    def _has_useful_data(details):
                        if not details:
                            return False
                        for c_dict in details.values():
                            if c_dict and any(len(lst) > 0 for lst in c_dict.values()):
                                return True
                        return False

                    if _has_useful_data(group_details):
                        fetch_successful = True
                        data_found_in_cycle = True
                    else:
                        log.warning(
                            f"No usable course detail data found for a group of "
                            f"{len(course_codes)} courses in term {term_id}."
                        )
                        fetch_successful = False

                except Exception as e:
                    log.error(f"Error fetching details for Term {term_id}: {e}")
                    fetch_successful = False

                if not fetch_successful:
                    failed_groups += 1
                    failed_in_a_row += 1
                    continue

                fetched_groups += 1
                failed_in_a_row = 0
                covered_courses += sum(1 for c in group_details.values() if c)

                # --- Record seat snapshots for all sections of watched courses ---
                try:
                    snapshot_batch = []
                    for (
                        course_code_snap,
                        course_sections_snap,
                    ) in group_details.items():
                        if not course_sections_snap:
                            continue
                        for (
                            _block_type_snap,
                            sections_list_snap,
                        ) in course_sections_snap.items():
                            for section_info_snap in sections_list_snap:
                                snap: dict[str, Any] = {
                                    "term_id": term_id,
                                    "course_code": course_code_snap,
                                    "section_key": section_info_snap["key"],
                                    "open_seats": section_info_snap["open_seats"],
                                    "total_seats": section_info_snap["total_seats"],
                                }
                                # Include extended fields if present
                                wl = section_info_snap.get("waitlist_size")
                                if wl is not None:
                                    snap["waitlist_size"] = wl
                                rc = section_info_snap.get("reserved_caps")
                                if rc is not None:
                                    snap["reserved_caps_json"] = json.dumps(rc)
                                at = section_info_snap.get("attrs")
                                if at is not None:
                                    snap["attrs_json"] = json.dumps(at)
                                snapshot_batch.append(snap)
                    if snapshot_batch:
                        self.storage.record_seat_snapshots_batch(snapshot_batch)
                except Exception:
                    log.exception(f"Error recording seat snapshots for term {term_id}")

                # Process requests for this group
                for req in requests_by_group[group_index]:
                    req_id = req.get("id")
                    if not isinstance(req_id, int):
                        continue

                    course_code = req["course_code"]
                    section_key = req["section_key"]
                    email, phone = req["email"], req["phone"]

                    # CHECK 2: Course in details?
                    if (
                        course_code not in group_details
                        or not group_details[course_code]
                    ):
                        continue

                    # CHECK 3: Section exists?
                    course_sections = group_details[course_code]
                    section_exists = False
                    current_open_seats = -1
                    matched_section: SectionInfo | None = None

                    for _block_type, sections_list in course_sections.items():
                        for section_info in sections_list:
                            if section_info["key"] == section_key:
                                section_exists = True
                                current_open_seats = section_info["open_seats"]
                                matched_section = section_info
                                break
                        if section_exists:
                            break

                    if not section_exists:
                        log.warning(
                            f"Section {section_key} missing. Marking as error. ID: {req_id}."
                        )
                        error_ids.append(req_id)
                        continue

                    # CHECK 4: Seats open?
                    if current_open_seats > 0:
                        # Before anything that can hold back the email
                        if pushes.wants(req_id):
                            try:
                                pushes.add(self._describe_opening(req, matched_section))
                            except Exception:
                                log.exception(
                                    f"Error preparing notification for ID {req_id}"
                                )

                        fail_count = req.get("notify_fail_count") or 0
                        last_attempt_str = req.get("last_notify_attempt_at")

                        # Give up after too many failed attempts rather than retrying forever.
                        if fail_count >= NOTIFY_MAX_ATTEMPTS:
                            log.error(
                                f"Request {req_id} exceeded max notify attempts "
                                f"({fail_count}). Marking as error."
                            )
                            error_ids.append(req_id)
                            continue

                        # Exponential backoff: skip re-queuing until enough time has
                        # passed since the last failed attempt for this request.
                        if last_attempt_str:
                            try:
                                last_attempt = datetime.fromisoformat(last_attempt_str)
                                if last_attempt.tzinfo is None:
                                    last_attempt = last_attempt.replace(tzinfo=UTC)
                                backoff = min(
                                    NOTIFY_BACKOFF_BASE_SECONDS * (2**fail_count),
                                    NOTIFY_BACKOFF_MAX_SECONDS,
                                )
                                elapsed = (
                                    datetime.now(UTC) - last_attempt
                                ).total_seconds()
                                if elapsed < backoff:
                                    continue  # still backing off; recheck next cycle
                            except ValueError:
                                pass

                        if email and email_utils.is_smtp_circuit_open():
                            log.warning(
                                f"SMTP circuit open — skipping notification queue "
                                f"for request {req_id} this cycle."
                            )
                            if not phone or req["texted_at"]:
                                continue
                            # Only a text for now. The watch stays pending for the email.
                            email = None

                        if not email and not self._can_text(phone):
                            continue  # without a log line, as this can go on for days

                        log.info(
                            f"Open seats ({current_open_seats}) for {course_code}! Preparing alert for {describe_contacts(email, phone)} (ID: {req_id})."
                        )

                        try:
                            alerts.add(
                                email,
                                phone,
                                self._describe_opening(req, matched_section),
                            )
                        except Exception:
                            log.exception(f"Error preparing alert for ID {req_id}")

        fetch_duration = time.monotonic() - fetch_start_time

        # --- Zombie Detection ---
        if pending_requests and not data_found_in_cycle:
            self.consecutive_empty_cycles += 1
            if self.consecutive_empty_cycles >= 3:
                log.warning("Session appears stale. Refreshing.")
                try:
                    self.fetcher.refresh_session()
                except Exception:
                    pass
                self.consecutive_empty_cycles = 0
        else:
            self.consecutive_empty_cycles = 0

        # --- Final DB Update ---
        # We need to update 'last_checked_at' for requests that were checked
        # but are NOT errors and were NOT handed off to the notification queue.

        processed_ids = set(error_ids) | alerts.queued_ids
        checked_ids_to_update = [
            rid for rid in all_pending_ids_this_cycle if rid not in processed_ids
        ]

        if error_ids or checked_ids_to_update:
            try:
                self.storage.update_request_statuses(
                    notified_ids=[],  # Workers handle this now
                    error_ids=error_ids,
                    checked_ids=checked_ids_to_update,
                )
            except Exception:
                log.exception("Failed to update request statuses in storage.")

        # --- Periodic Snapshot Cleanup (once every 24 hours) ---
        try:
            if time.time() - self._last_cleanup_time > 86400:  # 24 hours
                self.storage.cleanup_old_snapshots(days=30)
                self._last_cleanup_time = time.time()
        except Exception:
            log.exception("Error during periodic snapshot cleanup.")

        log.info(
            f"Finished periodic check for watched courses: "
            f"{fetched_groups} of {len(groups)} groups fetched, {failed_groups} failed, "
            f"{len(groups) - fetched_groups - failed_groups} skipped, "
            f"{covered_courses} of {sum(len(codes) for _, codes in groups)} courses "
            f"covered in {fetch_duration:.1f}s."
        )

    def _describe_opening(
        self, request: dict[str, Any], section: SectionInfo
    ) -> dict[str, Any]:
        """What the alerts say about a watched section that has seats."""
        term_id = request["term_id"]
        term_name = next(
            (t["name"] for t in self.get_terms() if t["id"] == term_id),
            f"Term ID {term_id}",
        )
        return {
            "request_id": request["id"],
            "course_code": request["course_code"],
            "term_id": term_id,
            "term_name": term_name,
            "section_display": request["section_display"],
            "section_key": request["section_key"],
            "open_seats": section["open_seats"],
            "teacher": section.get("teacher"),
            "schedule": _format_timeblocks_for_email(section.get("timeblocks")),
            "location": section.get("location"),
            "is_online": bool(section.get("attrs", {}).get("ONLN")),
        }

    def _can_text(self, phone: str) -> bool:
        """Whether a text can go out now without an email. Never raises."""
        try:
            return not self.sms.must_wait(phone)
        except Exception:
            log.exception("Could not check whether a text can be sent.")
            return False

    def _queue_alert(
        self,
        email: str,
        openings: list[dict[str, Any]],
        texts: dict[int, _TextAlert],
    ) -> set[int]:
        """
        Queues one alert for all of an address's openings, leaving out any request that
        is already queued or being sent from a previous cycle. `texts` has the text that
        follows the email, for the requests with a number.

        Returns:
            The IDs of all the given requests, since each is now with a worker.
        """
        with self._in_flight_lock:
            new_openings = [
                o for o in openings if o["request_id"] not in self._in_flight_req_ids
            ]
            self._in_flight_req_ids.update(o["request_id"] for o in new_openings)

        if new_openings:
            new_ids = [o["request_id"] for o in new_openings]
            texts = {id_: texts[id_] for id_ in new_ids if id_ in texts}
            for text in set(texts.values()):
                text.wait_for_email()
            self.notification_queue.put(
                {
                    "email": email,
                    "openings": new_openings,
                    "texts": texts,
                    "checked_at": datetime.now(UTC),
                }
            )
        return {o["request_id"] for o in openings}

    def _compare_term_lists(self, list1: list[TermInfo], list2: list[TermInfo]) -> bool:
        """Compares two lists of TermInfo dictionaries for equality based on id and name."""
        if len(list1) != len(list2):
            return False
        # Compare sets of tuples for content equality, ignoring order
        set1 = set((term.get("id"), term.get("name")) for term in list1)
        set2 = set((term.get("id"), term.get("name")) for term in list2)
        return set1 == set2

    def _compare_course_dicts(
        self, dict1: dict[str, list[str]], dict2: dict[str, list[str]]
    ) -> bool:
        """Compares two course dictionaries {term_id: [courses]} for equality."""
        if dict1.keys() != dict2.keys():
            return False
        for term_id in dict1:
            # Compare sorted lists of courses for content equality
            if sorted(dict1.get(term_id, [])) != sorted(dict2.get(term_id, [])):
                return False
        return True

    # --- Background Task Management ---

    def start_periodic_tasks(self, update_interval: int, check_interval: int):
        """
        Initializes and starts the background threads for periodic tasks.
        """
        # Intervals are passed from __init__, which uses config defaults or arguments
        update_interval = max(3600, update_interval)  # Minimum 1 hour
        check_interval = max(15, check_interval)  # Minimum 15 seconds

        # Thread for updating term/course lists
        self.update_thread = threading.Thread(
            target=self._term_course_update_loop,
            args=(
                update_interval,
                2,
            ),  # Pass interval and double-check delay (e.g., 2 seconds)
            daemon=True,
            name="TermCourseUpdater",
        )
        self.update_thread.start()
        log.info(
            f"Started background thread for term/course list updates (Interval: {update_interval}s)."
        )

        # Thread for checking watched courses
        self.check_thread = threading.Thread(
            target=self._watch_check_loop,
            args=(check_interval,),
            daemon=True,
            name="WatchChecker",
        )
        self.check_thread.start()
        log.info(
            f"Started background thread for checking watched courses (Interval: {check_interval}s)."
        )

        # --- Notification worker threads ---
        # Start a small pool of worker threads that will send emails asynchronously.
        # This decouples the slow SMTP send from the checker.
        for i in range(self.num_worker_threads):
            t = threading.Thread(
                target=self._notification_worker, daemon=True, name=f"EmailWorker-{i}"
            )
            t.start()
            self._worker_threads.append(t)
        log.info(f"Started {self.num_worker_threads} background email worker threads.")
        self.sms.start()
        self.push.start()
        # --- Notification worker threads ---

    def _term_course_update_loop(self, interval: int, double_check_delay_s: int):
        """
        Background loop to periodically update terms and courses using the fetcher.
        Includes a double-check mechanism for changes to avoid transient errors.
        Updates the internal caches. Handles errors gracefully.
        - If term fetches consistently return empty while cache had data, cache is preserved.
        - Similar logic is applied to course data for known terms.

        Args:
            interval: How often to run the update cycle (seconds).
            double_check_delay_s: How long to wait before performing the second check (seconds).
        """
        log.info(
            f"Term/Course Updater thread started. Update interval: {interval}s, Double-check delay: {double_check_delay_s}s."
        )
        # Perform the first update slightly sooner after startup, then use the full interval.
        # The initial sleep is handled by the fact that this loop runs, then sleeps at the end.
        # For the very first run after app start, an initial population is done in _initialize().
        # This loop is for periodic *updates*.
        log.info(
            f"Term/Course Updater: First periodic update will occur in approximately {interval} seconds after initial data load completes."
        )
        if self.shutdown_event.wait(interval):  # Initial sleep, early exit if shutdown
            return

        while not self.shutdown_event.is_set():
            log.info("Term/Course Updater: Running update cycle...")
            start_time = time.time()
            term_update_check_completed = False  # Tracks if the term check logic completed (not necessarily if cache was written)
            course_update_check_completed = False  # Tracks for courses

            # --- 1. Update Terms with Double-Check ---
            try:
                log.debug("Updater: Starting term update process.")
                with self.terms_lock:
                    cached_terms = self.terms.copy()  # Get current cached terms

                # --- First Fetch (Terms) ---
                log.debug("Updater: Performing first term fetch.")
                fetched_terms_1 = (
                    self.fetcher.fetch_terms()
                )  # Returns [] on error or if genuinely empty

                if not self._compare_term_lists(fetched_terms_1, cached_terms):
                    # Potential change detected. This condition is true if:
                    # 1. fetched_terms_1 is different from cached_terms (e.g., items added/removed/changed).
                    # 2. fetched_terms_1 is empty, but cached_terms was not (source down?).
                    # 3. cached_terms was empty, but fetched_terms_1 is not (source recovered/initial population).
                    log.info(
                        f"Updater: Potential term change detected or discrepancy with cache (Cache: {len(cached_terms)}, Fetched: {len(fetched_terms_1)}). Performing double-check..."
                    )
                    time.sleep(double_check_delay_s)

                    # --- Second Fetch (Terms) ---
                    log.debug("Updater: Performing second term fetch for confirmation.")
                    fetched_terms_2 = self.fetcher.fetch_terms()

                    if self._compare_term_lists(fetched_terms_1, fetched_terms_2):
                        # Both fetches are consistent with each other.
                        # Now, decide if this consistent result should update the cache.
                        if (
                            not fetched_terms_1 and cached_terms
                        ):  # Note: fetched_terms_1 is the same as fetched_terms_2 here
                            # Both fetches returned empty, but the cache was NOT empty.
                            # This is the "site down" or "site temporarily has no terms" scenario.
                            # We preserve the existing cache.
                            log.warning(
                                "Updater: Term update double-check confirmed an empty term list, but cache was not empty. "
                                "Assuming source is temporarily unavailable or has no terms listed. "
                                "Keeping existing cached terms."
                            )
                            term_update_check_completed = (
                                True  # Signifies the check logic completed for terms
                            )
                        else:
                            # Fetches are consistent AND (either they are not empty, OR cache was also empty and fetched is also empty).
                            # This is a legitimate update.
                            log.info(
                                f"Updater: Term change confirmed by double-check. Updating cache (Old: {len(cached_terms)} -> New: {len(fetched_terms_1)} terms)."
                            )
                            with self.terms_lock:
                                self.terms = (
                                    fetched_terms_1  # Update cache with confirmed data
                                )
                            term_update_check_completed = True
                    else:
                        # First and second fetches differ - transient issue or flapping.
                        log.warning(
                            "Updater: Term data inconsistent between first and second fetch. "
                            "Change ignored for this cycle. Keeping existing cached terms."
                        )
                        term_update_check_completed = (
                            True  # Signifies the check logic completed
                        )
                else:
                    # First fetch matches cache - no change needed.
                    log.debug(
                        f"Updater: Terms refreshed, no changes detected compared to cache ({len(cached_terms)} terms)."
                    )
                    term_update_check_completed = True  # Mark as checked successfully

            except Exception:
                log.exception("Updater: Unhandled error during term update process.")
                # term_update_check_completed remains False if an exception occurred before logical completion

            # --- 2. Update Courses with Double-Check ---
            current_terms_ids_for_courses = []
            if term_update_check_completed:  # Only proceed if term check logic finished
                with self.terms_lock:  # Use the potentially updated terms
                    current_terms_ids_for_courses = [term["id"] for term in self.terms]

            if not current_terms_ids_for_courses:
                if term_update_check_completed:
                    log.warning(
                        "Updater: No terms available in current cache (or terms legitimately became empty) to fetch courses for."
                    )
                    course_update_check_completed = (
                        True  # No courses to check, so this part is 'complete'
                    )
                else:
                    log.warning(
                        "Updater: Term update check did not complete successfully; skipping course updates for potentially stale/empty term list."
                    )
                    # course_update_check_completed remains False
            else:  # current_terms_ids_for_courses has content
                try:
                    log.debug(
                        f"Updater: Starting course update process for {len(current_terms_ids_for_courses)} terms."
                    )
                    with self.courses_lock:
                        cached_courses = {k: v.copy() for k, v in self.courses.items()}

                    # --- First Fetch (Courses - All Terms based on current_terms_ids_for_courses) ---
                    log.debug(
                        "Updater: Performing first course fetch for all current terms."
                    )
                    fetched_courses_1: dict[str, list[str]] = {}
                    # Ensure all terms in current_terms_ids_for_courses get an entry in fetched_courses_1,
                    # even if their fetch fails (value might be None or missing then, handled later)
                    for term_id in current_terms_ids_for_courses:
                        try:
                            courses_list = self.fetcher.fetch_courses_for_term(term_id)
                            fetched_courses_1[term_id] = (
                                courses_list  # Store even if empty list
                            )
                            time.sleep(0.1)  # Small polite delay
                        except Exception as e:
                            log.error(
                                f"Updater: Error during first course fetch for term {term_id}: {e}. This term might be missing from fetched_courses_1."
                            )
                            # We don't set overall failure here, _compare_course_dicts will handle discrepancies

                    if not self._compare_course_dicts(
                        fetched_courses_1, cached_courses
                    ):
                        # Potential change, or discrepancy due to partial fetch success/failure
                        log.info(
                            f"Updater: Potential course change detected or discrepancy with cache. "
                            f"(Cache terms with courses: {len(cached_courses)}, Fetched terms with courses this attempt: {len(fetched_courses_1)}). "
                            f"Performing double-check..."
                        )
                        time.sleep(double_check_delay_s)

                        # --- Second Fetch (Courses - All Terms) ---
                        log.debug(
                            "Updater: Performing second course fetch for confirmation."
                        )
                        fetched_courses_2: dict[str, list[str]] = {}
                        for term_id in (
                            current_terms_ids_for_courses
                        ):  # Re-fetch for all current terms
                            try:
                                courses_list_2 = self.fetcher.fetch_courses_for_term(
                                    term_id
                                )
                                fetched_courses_2[term_id] = courses_list_2
                                time.sleep(0.1)
                            except Exception as e:
                                log.error(
                                    f"Updater: Error during *second* course fetch for term {term_id}: {e}. This term might be missing from fetched_courses_2."
                                )

                        if self._compare_course_dicts(
                            fetched_courses_1, fetched_courses_2
                        ):
                            # Both course fetches are consistent with each other.
                            # Now, apply the "don't wipe if fetched empty but cache wasn't" logic.

                            # Check if the consistent fetched result is effectively empty for all terms.
                            # This means all lists in fetched_courses_1 (and fetched_courses_2) are empty,
                            # OR some terms might be missing from the fetch if their individual fetch failed both times.
                            # We primarily care if the *overall data content* is empty.
                            is_fetched_content_empty = not any(
                                fetched_courses_1.get(tid)
                                for tid in current_terms_ids_for_courses
                                if fetched_courses_1.get(tid) is not None
                            )

                            # Check if the cache had actual course data for any of the current terms.
                            had_cached_content = any(
                                cached_courses.get(tid)
                                for tid in current_terms_ids_for_courses
                                if cached_courses.get(tid) is not None
                            )

                            if is_fetched_content_empty and had_cached_content:
                                # Fetched result is empty for all current terms, but cache previously had course data for these terms.
                                # Assume source is temporarily not listing courses for these terms. Preserve cache.
                                log.warning(
                                    "Updater: Course update double-check confirmed an empty set of course lists for current terms, "
                                    "but cache previously had course data for these terms. Assuming source is temporarily not listing courses. "
                                    "Keeping existing cached courses for these terms."
                                )
                                course_update_check_completed = True
                            else:
                                # Legitimate update for courses (changed, or genuinely became empty and cache should reflect that).
                                # Or, cache was empty and fetch is also empty/has new data.
                                old_term_count_courses = len(cached_courses)
                                old_total_courses_val = sum(
                                    len(v) for v in cached_courses.values() if v
                                )  # Sum lengths of non-None lists
                                new_term_count_courses = len(fetched_courses_1)
                                new_total_courses_val = sum(
                                    len(v) for v in fetched_courses_1.values() if v
                                )

                                log.info(
                                    f"Updater: Course data change confirmed by double-check for current terms. Updating cache. "
                                    f"Terms with courses in cache: {old_term_count_courses} -> {new_term_count_courses} (in fetch for current terms), "
                                    f"Total courses in cache: {old_total_courses_val} -> {new_total_courses_val} (in fetch for current terms)"
                                )
                                with self.courses_lock:
                                    # Prune old terms from courses cache if they are no longer in current_terms_ids_for_courses
                                    for term_id_in_cache in list(
                                        self.courses.keys()
                                    ):  # Iterate over a copy of keys
                                        if (
                                            term_id_in_cache
                                            not in current_terms_ids_for_courses
                                        ):
                                            log.info(
                                                f"Updater: Removing course data for obsolete term '{term_id_in_cache}' from course cache."
                                            )
                                            del self.courses[term_id_in_cache]
                                    # Update/add course data for current terms
                                    for (
                                        term_id,
                                        courses_list,
                                    ) in fetched_courses_1.items():
                                        if (
                                            term_id in current_terms_ids_for_courses
                                        ):  # Ensure we only update for terms we intended to check
                                            self.courses[term_id] = courses_list
                                course_update_check_completed = True
                        else:
                            # First and second course fetches are inconsistent.
                            log.warning(
                                "Updater: Course data inconsistent between first and second fetch for current terms. "
                                "Change ignored for this cycle. Keeping existing cached courses."
                            )
                            course_update_check_completed = True
                    else:
                        # First course fetch matches cache for current terms - no change needed.
                        log.debug(
                            "Updater: Courses refreshed for current terms, no changes detected compared to cache."
                        )
                        course_update_check_completed = True

                except Exception:
                    log.exception(
                        "Updater: Unhandled error during course update process."
                    )
                    # course_update_check_completed remains False

            # --- 3. Refresh Termbundle Labels ---
            try:
                log.debug("Updater: Refreshing termbundle labels...")
                tb = self.fetcher.fetch_termbundle()
                with self.termbundle_lock:
                    self.termbundle = tb
                log.debug("Updater: Termbundle labels refreshed successfully.")
            except Exception:
                log.exception("Updater: Error refreshing termbundle labels.")

            # --- Cycle Finish ---
            duration = time.time() - start_time
            log.info(
                f"Term/Course Updater: Update cycle finished. "
                f"Term check completed: {'Yes' if term_update_check_completed else 'No/Failed'}, "
                f"Course check completed: {'Yes' if course_update_check_completed else 'No/Failed'}. "
                f"(Took {duration:.2f}s)"
            )

            log.info(f"Term/Course Updater sleeping for {interval} seconds...")
            self.shutdown_event.wait(interval)

    def _watch_check_loop(self, interval: int):
        """
        Background loop to periodically check watched courses using storage and fetcher.
        Sends notifications via email_utils and updates storage. Handles errors gracefully.
        """
        log.info(f"Watch Checker thread started. Check interval: {interval}s.")
        log.info(f"Watch Checker: Performing initial check in {interval} seconds...")
        if self.shutdown_event.wait(
            interval
        ):  # Wait before first check, early exit if shutdown
            return

        while not self.shutdown_event.is_set():
            log.info("Watch Checker: Running check cycle...")
            start_time = time.time()
            try:
                # This method now orchestrates calls to storage and fetcher, and handles internal errors
                self._check_watched_courses()
            except Exception:
                # Log exceptions but continue running the loop
                log.exception(
                    "Watch Checker: Unhandled error during periodic check cycle processing"
                )
            finally:
                # This block ALWAYS executes, ensuring the loop's state is logged.
                duration = time.time() - start_time
                log.info(f"Watch Checker: Finished check cycle. (Took {duration:.2f}s)")
                log.info(f"Watch Checker sleeping for {interval} seconds...")
                self.shutdown_event.wait(interval)

    def _notification_worker(self):
        """
        Background thread that pulls alerts from the queue, sends them over a
        persistent, reused SMTP connection, and updates the database status and backoff
        bookkeeping of every request in them.
        Task shape: {'email': str, 'openings': list[dict], 'texts': dict[int, _TextAlert],
        'checked_at': datetime}
        """
        sender = email_utils.PersistentSmtpSender()
        try:
            while True:
                task = self.notification_queue.get()
                if task is None:  # Sentinel value for shutdown
                    self.notification_queue.task_done()
                    break
                to_text = []
                try:
                    to_text = self._send_alert(sender, task)
                except Exception:
                    log.exception("Unexpected error in notification worker loop.")
                finally:
                    with self._in_flight_lock:
                        self._in_flight_req_ids.difference_update(
                            o["request_id"] for o in task["openings"]
                        )
                    for text in set(task["texts"].values()):
                        text.finish(
                            [
                                o
                                for o in to_text
                                if task["texts"].get(o["request_id"]) is text
                            ]
                        )
                    self.notification_queue.task_done()
        finally:
            sender.close()

    def _send_alert(
        self, sender: email_utils.PersistentSmtpSender, task: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """
        Sends one alert and records the outcome for each request in it. If the send
        fails, they all stay pending and back off, so the next attempt is for all of them.

        Returns:
            The openings that a text can follow for: those that were emailed, or if that
            isn't possible now, those that can be texted without waiting for it.
        """
        email = task["email"]

        # Requests can be cancelled while they wait in the queue. This also catches a
        # request that was notified after the checker read it as pending.
        pending_ids = self.storage.get_pending_ids(
            [o["request_id"] for o in task["openings"]]
        )
        openings = [o for o in task["openings"] if o["request_id"] in pending_ids]
        if not openings:
            log.info("Notification worker: nothing in this alert is pending; skipped.")
            return []
        req_ids = [o["request_id"] for o in openings]

        stop_token = alert_links.create_stop_token(email)
        email_content = email_utils.create_seat_alert(
            openings, alert_links.stop_page_url(stop_token), task["checked_at"]
        )
        if not email_content:
            log.error(f"Email generation failed for requests {req_ids}")
            return []
        subject, html_body, text_body = email_content

        try:
            success = sender.send(
                email,
                subject,
                html_body,
                text_body,
                headers=alert_links.unsubscribe_headers(stop_token),
            )
        except EmailRecipientInvalidError as invalid_err:
            # Permanent failure for this address; mark its requests as error in DB
            log.error(
                f"Notification worker: invalid email recipient for requests {req_ids}: {invalid_err}"
            )
            self.storage.update_request_statuses(
                notified_ids=[], error_ids=req_ids, checked_ids=[]
            )
            return []
        except Exception as send_err:
            log.warning(
                f"Notification worker: transient error sending email for requests {req_ids} to '{email}': {send_err}"
            )
            success = False

        if success:
            # Status first: a request left pending would be alerted again
            self.storage.update_request_statuses(
                notified_ids=req_ids, error_ids=[], checked_ids=[]
            )
            # One line per email, in the wording the dashboard counts sent emails by
            others = f" (same email: {req_ids[1:]})" if len(req_ids) > 1 else ""
            log.info(
                f"Notification worker: marked request {req_ids[0]} as notified{others}."
            )
        elif email_utils.is_sending_limit_reached():
            # Not about this alert, so it doesn't use up the requests' attempts
            log.warning(
                f"Notification worker: sending limit reached, requests {req_ids} stay pending."
            )
            return self._can_text_now(task, openings)
        else:
            # Leave the requests pending; the check loop retries on its own schedule
            log.warning(
                f"Notification worker: send failed for requests {req_ids}, will back off and retry."
            )
        for req_id in req_ids:
            self.storage.record_notify_attempt(req_id, success=success)
        return openings if success else self._can_text_now(task, openings)

    def _can_text_now(
        self, task: dict[str, Any], openings: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """
        Which openings to text although their email failed. The others are left for the
        next attempt, without a log line each time.
        """
        texts = task["texts"]
        return [
            o
            for o in openings
            if (text := texts.get(o["request_id"])) and self._can_text(text.phone)
        ]

    def shutdown(self):
        """Gracefully stops all background threads and drains the notification queue."""
        log.info("Client shutdown initiated. Stopping background threads...")
        self.shutdown_event.set()

        # Join main orchestration threads if they are alive (timeout to prevent hanging forever)
        if self.update_thread and self.update_thread.is_alive():
            self.update_thread.join(timeout=5)
        if self.check_thread and self.check_thread.is_alive():
            self.check_thread.join(timeout=5)

        # Stop workers by queuing sentinel values
        log.info("Stopping email workers and draining queue...")
        for _ in range(self.num_worker_threads):
            self.notification_queue.put(None)

        # Wait for workers to finish current emails and hit sentinels
        for t in self._worker_threads:
            if t.is_alive():
                t.join(timeout=10)
        self.sms.stop()
        self.push.stop()

        log.info("Client shutdown complete.")
