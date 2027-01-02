# src/timetable_checker/push_alerts.py
"""
Optional browser notifications about open seats, also while the site is closed.

They are an extra to the emails and don't depend on them: a notification goes out as soon
as the seat is seen, whether or not the email can be sent. A watch is marked for a device
before its notification is sent (see PushStorage.reserve), so there is one at most, also
while the watch stays pending for its email. Watching again clears the mark.

Notifications have their own threads, so that a slow push service can't hold up anything.
"""

import json
import logging
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from . import web_push
from .push_storage import PushStorage
from .web_push import Outcome, PushDevice, VapidKey, load_vapid_key

log = logging.getLogger(__name__)

WORKER_THREADS = 4
CLEAN_UP_INTERVAL_SECONDS = 30 * 60

# How long to wait before the second, third and fourth try, unless the push service asks
# for more
RETRY_SECONDS = (30, 120, 300)
# Seats are usually gone by then
MAX_AGE_SECONDS = 10 * 60
# How long to leave a push service alone that didn't answer, so that it doesn't keep all
# threads waiting
NO_ANSWER_PAUSE_SECONDS = 60

MAX_LISTED_SECTIONS = 4


def _seats(opening: dict[str, Any]) -> str:
    seats = opening["open_seats"]
    return f"{seats} seat{'' if seats == 1 else 's'}"


def build_notification(openings: list[dict[str, Any]]) -> dict[str, Any]:
    """What the service worker (frontend/public/sw.js) shows, and opens on a click."""
    # A device can have the same section on watches of two addresses
    sections = list({(o["term_id"], o["section_key"]): o for o in openings}.values())
    names = [f"{o['course_code']} {o['section_display']}" for o in sections]
    courses = {(o["term_id"], o["course_code"]) for o in sections}
    if len(courses) == 1:
        [(term_id, course_code)] = courses
        url = f"/?{urlencode({'term': term_id, 'course': course_code})}"
    else:
        url = "/?view=manage"
    if len(sections) == 1:
        [name], [opening] = names, sections
        return {
            "title": name,
            "body": f"{_seats(opening)} open",
            "url": url,
            "tag": f"{opening['term_id']} {opening['section_key']}",
        }
    lines = [
        f"{name}: {_seats(opening)}"
        for name, opening in zip(names, sections, strict=True)
    ]
    if len(lines) > MAX_LISTED_SECTIONS:
        hidden = len(lines) - MAX_LISTED_SECTIONS + 1
        lines[-hidden:] = [f"and {hidden} more"]
    return {
        "title": f"{len(sections)} sections open",
        "body": "\n".join(lines),
        "url": url,
    }


class PushBatch:
    """
    Collects the openings found in one check cycle and hands them over as one
    notification per device, once no later group has a watch for the device.
    """

    def __init__(
        self,
        requests_by_group: list[list[dict[str, Any]]],
        devices: dict[int, list[int]],
        send: Callable[[int, list[dict[str, Any]]], None],
    ):
        """
        Args:
            requests_by_group: The pending requests of each group, in the order the
                               groups will be checked.
            devices: The IDs of the devices for each request ID.
            send: Queues the notification of one device.
        """
        self._devices = devices
        self._send = send
        self._last_group_index = {
            device_id: index
            for index, requests in enumerate(requests_by_group)
            for request in requests
            for device_id in devices.get(request["id"], ())
        }
        self._openings: dict[int, list[dict[str, Any]]] = defaultdict(list)

    def wants(self, request_id: int) -> bool:
        return request_id in self._devices

    def add(self, opening: dict[str, Any]):
        for device_id in self._devices.get(opening["request_id"], ()):
            self._openings[device_id].append(opening)

    def send_ready(self, next_group_index: float):
        for device_id in list(self._openings):
            if self._last_group_index[device_id] < next_group_index:
                self._send(device_id, self._openings.pop(device_id))

    def close(self):
        """Hands over everything that is left."""
        self.send_ready(float("inf"))


@dataclass
class _Alert:
    """What one device is waiting for. The openings are by request ID, with their time."""

    due: float
    tries: int = 0
    openings: dict[int, tuple[float, dict[str, Any]]] = field(default_factory=dict)


class PushAlerts:
    """Does nothing at all unless there is a VAPID key."""

    def __init__(self, db_path: str, key: VapidKey | None = None):
        if key is None:
            key, problem = load_vapid_key()
            if problem:
                log.error(f"Browser notifications are off: {problem}.")
        self._key = key
        self._storage = PushStorage(db_path)
        self._waiting: dict[int, _Alert] = {}  # by device ID
        self._changed = threading.Condition()  # also guards _waiting and _stopped
        self._stopped = False
        self._paused_hosts: dict[str, float] = {}
        self._next_clean_up = 0.0
        self._threads: list[threading.Thread] = []

    @property
    def public_key(self) -> str | None:
        """What a browser needs to subscribe, or None if notifications are off."""
        return self._key.public if self._key else None

    # --- For the check loop ---

    def waiting(self) -> dict[int, list[int]]:
        """
        The devices to notify for each pending request. Never raises: the emails have to
        work without this.
        """
        if not self._key:
            return {}
        try:
            return self._storage.waiting()
        except sqlite3.Error:
            log.exception("Could not read which devices to notify.")
            return {}

    def alert(self, device_id: int, openings: list[dict[str, Any]]):
        """Queues a notification about all of these openings. Returns straight away."""
        now = time.monotonic()
        with self._changed:
            # Newer openings join a notification that waits for its next try
            alert = self._waiting.setdefault(device_id, _Alert(due=now))
            alert.openings |= {o["request_id"]: (now, o) for o in openings}
            self._changed.notify()

    # --- For the API ---

    def watches_on(self, email: str, device: PushDevice) -> list[int]:
        """The pending watches of an address that notify this device."""
        return self._storage.watches_on(email, device)

    def turn_on(self, email: str, device: PushDevice) -> list[int]:
        """Notifies this device too for all pending watches of an address."""
        return self._storage.turn_on(email, device)

    def turn_off(self, email: str, device: PushDevice):
        self._storage.turn_off(email, device)

    def replace_device(self, old_endpoint: str, device: PushDevice):
        self._storage.replace_device(old_endpoint, device)

    # --- Background threads ---

    def start(self):
        if not self._key:
            return
        for i in range(WORKER_THREADS):
            thread = threading.Thread(
                target=self._work, daemon=True, name=f"PushWorker-{i}"
            )
            thread.start()
            self._threads.append(thread)
        log.info("Browser notifications are on.")

    def stop(self):
        """Lets the threads send what is due, for a few seconds."""
        with self._changed:
            self._stopped = True
            self._changed.notify_all()
        give_up_at = time.monotonic() + 10
        for thread in self._threads:
            thread.join(timeout=max(0.0, give_up_at - time.monotonic()))

    def _work(self):
        while True:
            try:
                self._clean_up()
                task = self._next()
                if task:
                    self._send_alert(*task)
                elif self._stopped:
                    return
            except Exception:
                log.exception("Unexpected error in a notification worker.")

    def _clean_up(self):
        with self._changed:
            if time.monotonic() < self._next_clean_up:
                return
            self._next_clean_up = time.monotonic() + CLEAN_UP_INTERVAL_SECONDS
        self._storage.clean_up()

    def _next(self) -> tuple[int, _Alert] | None:
        """
        Waits for a notification that is due, and takes it. Returns None at the end, and
        when it is time to clean up.
        """
        with self._changed:
            while True:
                now = time.monotonic()
                device_id = min(
                    self._waiting, key=lambda id_: self._waiting[id_].due, default=None
                )
                due = float("inf")
                if device_id is not None:
                    due = self._waiting[device_id].due
                if due <= now:
                    return device_id, self._waiting.pop(device_id)
                if self._stopped or now >= self._next_clean_up:
                    return None
                self._changed.wait(min(due, self._next_clean_up) - now)

    # --- Sending ---

    def _send_alert(self, device_id: int, alert: _Alert):
        now = time.monotonic()
        fresh = {
            request_id: (seen_at, opening)
            for request_id, (seen_at, opening) in alert.openings.items()
            if now - seen_at < MAX_AGE_SECONDS
        }
        # The person may have stopped it, or got it, since it was queued
        reservation = self._storage.reserve(device_id, fresh.keys())
        if not reservation:
            return
        device, wanted = reservation
        openings = [fresh[request_id][1] for request_id in sorted(wanted)]

        pause = self._paused_hosts.get(device.host, 0) - now
        if pause > 0:
            result = web_push.SendResult(Outcome.UNREACHABLE, retry_after=pause)
        else:
            message = build_notification(openings)
            # It can arrive up to an hour later
            message["time"] = int(time.time() * 1000)
            payload = json.dumps(message, ensure_ascii=False).encode()
            result = web_push.send(self._key, device, payload)
            if result.outcome in (Outcome.UNREACHABLE, Outcome.NO_ANSWER):
                until = time.monotonic() + NO_ANSWER_PAUSE_SECONDS
                self._paused_hosts[device.host] = until
        status = f" (HTTP {result.status})" if result.status else ""
        log.log(
            logging.INFO if result.outcome is Outcome.ACCEPTED else logging.WARNING,
            f"Notification to device {device_id} at {device.host} for requests "
            f"{sorted(wanted)}: {result.outcome.name}{status}.",
        )
        if result.outcome is Outcome.GONE:
            self._storage.remove_device(device_id)
        elif result.outcome in (Outcome.TRY_AGAIN, Outcome.UNREACHABLE):
            alert.openings = {request_id: fresh[request_id] for request_id in wanted}
            self._try_again(device_id, alert, result.retry_after)
        # Any other one stays marked as sent: it was, or may have been, or won't work
        # the next time either

    def _try_again(self, device_id: int, alert: _Alert, retry_after: float):
        if alert.tries < len(RETRY_SECONDS):
            delay = max(RETRY_SECONDS[alert.tries], retry_after)
        else:
            delay = MAX_AGE_SECONDS
        if delay >= MAX_AGE_SECONDS:
            # It stays marked as sent, as the checks would queue it again otherwise
            log.warning(f"Gave up on a notification to device {device_id}.")
            return
        request_ids = list(alert.openings)
        with self._changed:
            newer = self._waiting.get(device_id)
            if newer:
                alert.openings |= newer.openings
            alert.due = time.monotonic() + delay
            alert.tries += 1
            self._waiting[device_id] = alert
            self._changed.notify()
        # Only now, so that the next check adds to this one instead of sending at once
        self._storage.release(device_id, request_ids)
