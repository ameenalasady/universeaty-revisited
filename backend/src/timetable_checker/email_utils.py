import logging
import os
import re
import smtplib
import ssl
import threading
import time
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any

from jinja2 import (
    Environment,
    FileSystemLoader,
    TemplateNotFound,
    TemplateSyntaxError,
    select_autoescape,
)

# --- Import Configuration First ---
from .config import (
    AUTH_TOKEN_EXPIRY_MINUTES,
    DATABASE_PATH,
    EMAIL_CONFIG_PROBLEMS,
    EMAIL_DAILY_WARN_THRESHOLDS,
    EMAIL_PASSWORD,
    EMAIL_RATE_PER_MINUTE,
    EMAIL_REPLY_TO,
    EMAIL_SENDER,
    SMTP_CIRCUIT_COOLDOWN_SECONDS,
    SMTP_CIRCUIT_FAILURE_THRESHOLD,
    SMTP_PROVIDERS,
    SUPPORT_LINK,
    TEMPLATE_DIR,
    UNIVERSEATY_URL,
)
from .email_quota import DailyQuota, LimitRefusal
from .exceptions import EmailRecipientInvalidError
from .terms import TORONTO

# --- SMTP Connection Settings ---
SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_CONNECT_TIMEOUT_SECONDS = 20
# Recycle persistent connections before Gmail idles them out (~10 min).
SMTP_CONNECTION_MAX_AGE_SECONDS = 540
# How long to leave a provider alone after it says that a sending limit is reached.
# Gmail's limit can lift at any time within 24 hours, so this is kept short.
SENDING_LIMIT_PAUSE_SECONDS = 15 * 60

# Each of these has an .html and a .txt file
ALERT_TEMPLATE = "notification_template"
COMBINED_ALERT_TEMPLATE = "combined_notification_template"
AUTH_TEMPLATE = "auth_email"

# How many sections a combined alert describes in full. Any others are still named,
# with their open seats, in a short list under their course. Gmail cuts off emails
# over about 100 KB, which would hide the stop link.
MAX_DETAILED_SECTIONS = 20

# Get a logger specific to this module
log = logging.getLogger(__name__)

# --- Setup Jinja2 Environment ---
jinja_env = None  # Initialize to None
try:
    # FileSystemLoader looks for templates in the specified directory
    # autoescape helps prevent XSS if you were inserting user-generated content
    # Check if the directory exists using os.path.isdir and imported TEMPLATE_DIR
    if os.path.isdir(TEMPLATE_DIR):
        jinja_env = Environment(
            loader=FileSystemLoader(TEMPLATE_DIR),
            autoescape=select_autoescape(["html", "xml"]),  # Good practice
            trim_blocks=True,
            lstrip_blocks=True,
        )
        site_url = UNIVERSEATY_URL.rstrip("/")
        jinja_env.globals.update(
            site_url=site_url,
            manage_url=f"{site_url}/?view=manage",
            support_url=SUPPORT_LINK,
        )
        log.info(f"Jinja2 Environment initialized. Template directory: {TEMPLATE_DIR}")
    else:
        log.error(f"Jinja2 template directory not found: {TEMPLATE_DIR}")

except Exception:
    log.exception(
        "FATAL: Failed to initialize Jinja2 Environment."
    )  # Log full traceback


class _UnwrappedHeader(str):
    """
    A header value that is written on one line, exactly as given. By default, the email
    library encodes long URLs as =?utf-8?q?...?= text, which mail apps don't accept in
    List-Unsubscribe.
    """

    name: str

    def __new__(cls, name: str, value: str):
        if "\r" in value or "\n" in value:
            raise ValueError(f"Line break in the value of the {name} header.")
        header = super().__new__(cls, value)
        header.name = name
        return header

    def fold(self, *, policy) -> str:
        return f"{self.name}: {self}{policy.linesep}"


# --- Shared Rate Limiter ---
# Paces ALL outbound sends of a provider (across every worker) to a steady rate
# instead of bursting, regardless of how many requests are queued at once.
class _RateLimiter:
    def __init__(self, rate_per_minute: int):
        self._interval = 60.0 / max(rate_per_minute, 1)
        self._lock = threading.Lock()
        self._next_allowed = time.monotonic()

    def acquire(self):
        with self._lock:
            now = time.monotonic()
            wait = self._next_allowed - now
            self._next_allowed = max(now, self._next_allowed) + self._interval
        if wait > 0:
            time.sleep(wait)


# --- SMTP Circuit Breaker ---
# Trips after repeated consecutive SMTP failures of a provider (any worker, any
# connection) and blocks further attempts with it for a cooldown period. Protects
# against exactly the failure mode that caused the DNS/connection storm: retrying
# nonstop into an actively-failing Gmail endpoint.
class _CircuitBreaker:
    def __init__(self, provider_name: str):
        self._provider_name = provider_name
        self.limit_refusal = LimitRefusal(provider_name, DATABASE_PATH)
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._limited_until = 0.0

    def is_open(self) -> bool:
        with self._lock:
            return time.monotonic() < self._open_until

    def is_limited(self) -> bool:
        """Whether it is open because the provider's sending limit is reached."""
        with self._lock:
            return time.monotonic() < self._limited_until

    def record_sending_limit(self):
        with self._lock:
            self._limited_until = time.monotonic() + SENDING_LIMIT_PAUSE_SECONDS
            self._open_until = self._limited_until
        log.error(
            f"The sending limit of {self._provider_name} is reached. Pausing its sends "
            f"for {SENDING_LIMIT_PAUSE_SECONDS}s."
        )
        self.limit_refusal.record()

    def record_success(self):
        with self._lock:
            if self._consecutive_failures or self._open_until:
                log.info(
                    f"SMTP circuit breaker for {self._provider_name} reset after "
                    f"successful send."
                )
            self._consecutive_failures = 0
            self._open_until = 0.0
            self._limited_until = 0.0
        self.limit_refusal.clear()

    def record_failure(self):
        with self._lock:
            if time.monotonic() < self._limited_until:
                return  # Already paused, and the provider itself works
            self._consecutive_failures += 1
            if (
                self._consecutive_failures >= SMTP_CIRCUIT_FAILURE_THRESHOLD
                and time.monotonic() >= self._open_until
            ):
                self._open_until = time.monotonic() + SMTP_CIRCUIT_COOLDOWN_SECONDS
                log.error(
                    f"SMTP circuit breaker OPEN for {self._provider_name} after "
                    f"{self._consecutive_failures} consecutive failures. Pausing its "
                    f"sends for {SMTP_CIRCUIT_COOLDOWN_SECONDS}s."
                )


# --- Providers ---
class _Provider:
    """An SMTP account to send through, with its own pacing, breaker and quota."""

    def __init__(
        self,
        name: str,
        host: str,
        port: int,
        username: str | None,
        password: str | None,
        sender: str | None,
        implicit_tls: bool,
        quota: DailyQuota | None = None,
        auth_reserve: int = 0,
    ):
        self.name = name
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.sender = sender
        self.implicit_tls = implicit_tls
        self.quota = quota
        self.auth_reserve = auth_reserve  # part of the quota that alerts can't use
        self.rate_limiter = _RateLimiter(EMAIL_RATE_PER_MINUTE)
        self.circuit = _CircuitBreaker(name)

    def has_room_for_alert(self) -> bool:
        """Whether our own daily limit still allows a seat alert."""
        return self.quota is None or self.quota.has_room(self.auth_reserve)


def _build_providers() -> list[_Provider]:
    """Returns the providers in the order to try them. Gmail is always the last."""
    for problem in EMAIL_CONFIG_PROBLEMS:
        log.warning(problem)

    gmail = _Provider(
        name="Gmail",
        host=SMTP_SERVER,
        port=SMTP_PORT,
        username=EMAIL_SENDER,
        password=EMAIL_PASSWORD,
        sender=EMAIL_SENDER,
        implicit_tls=True,
    )
    if not SMTP_PROVIDERS:
        return [gmail]

    described = ", then through ".join(
        f"{settings.host} as {settings.sender}, up to {settings.daily_limit} a day "
        f"({settings.auth_reserve} of them kept for access codes)"
        for settings in SMTP_PROVIDERS
    )
    log.info(f"Sending emails through {described}, with Gmail as the backup.")
    return [
        _Provider(
            name=settings.host,
            host=settings.host,
            port=settings.port,
            username=settings.username,
            password=settings.password,
            sender=settings.sender,
            implicit_tls=settings.port == 465,
            quota=DailyQuota(settings.host, settings.daily_limit, DATABASE_PATH),
            auth_reserve=settings.auth_reserve,
        )
        for settings in SMTP_PROVIDERS
    ] + [gmail]


_providers = _build_providers()


def is_smtp_circuit_open() -> bool:
    """Returns True if no provider can currently take a seat alert (sends should be skipped)."""
    return all(
        provider.circuit.is_open() or not provider.has_room_for_alert()
        for provider in _providers
    )


def is_sending_limit_reached() -> bool:
    """
    Returns True if no email can be sent now and the last resort, Gmail, is at its
    sending limit. A failed send then says nothing about that email, so it shouldn't
    use up one of the request's attempts.
    """
    return _providers[-1].circuit.is_limited() and is_smtp_circuit_open()


def are_alerts_paused() -> bool:
    """
    Returns True if seat alerts can't be sent because every provider is at its sending
    limit, for the notice on the website. Unlike is_sending_limit_reached(), this stays
    True when the pause after a refusal ends, until that provider accepts an email or
    another one has room for alerts again. Other failures don't count, as they aren't a
    limit. Never contacts a provider.
    """
    gmail_is_backup = len(_providers) > 1
    return all(
        provider.circuit.limit_refusal.still_counts(
            SENDING_LIMIT_PAUSE_SECONDS, resets_daily=gmail_is_backup
        )
        or not provider.has_room_for_alert()
        # Gmail first: normally it has no refusal, which settles it
        for provider in reversed(_providers)
    )


# --- Daily Send Cap Warning ---
# Personal Gmail accounts are limited to roughly 500 recipients/24h. We don't enforce
# this (see EMAIL_DAILY_WARN_THRESHOLDS in config), just log loudly as we approach it.
# Only counts Gmail sends; the other providers have their own DailyQuota.
_daily_lock = threading.Lock()
_daily_count = 0
_daily_date = None
_daily_warned: set[int] = set()


def _record_daily_send():
    global _daily_count, _daily_date
    today = datetime.now(UTC).date()
    with _daily_lock:
        if _daily_date != today:
            _daily_date = today
            _daily_count = 0
            _daily_warned.clear()
        _daily_count += 1
        count = _daily_count
        pending_warnings = [
            t
            for t in EMAIL_DAILY_WARN_THRESHOLDS
            if count >= t and t not in _daily_warned
        ]
        _daily_warned.update(pending_warnings)
    for threshold in pending_warnings:
        log.warning(
            f"Sent {count} emails today via {EMAIL_SENDER} — approaching Gmail's "
            f"~500/day personal account sending limit (threshold: {threshold})."
        )


# --- Email Content Generation ---


def _one_line(value: Any) -> str:
    """
    Course data comes from MyTimetable. A line break or another control character in it
    must not reach the subject, which can't have any, or add lines to the text version.
    """
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", str(value or "")).split())


def _mytimetable_url(term_id: str, course_code: str) -> str:
    return (
        f"https://mytimetable.mcmaster.ca/criteria.jsp?term={term_id}"
        f"&course_0_0={course_code.replace(' ', '-')}"
    )


def _toronto_time(moment: datetime) -> str:
    """For example "Jan 5, 2:05 PM"."""
    local = moment.astimezone(TORONTO)
    return f"{local:%b} {local.day}, {local.hour % 12 or 12}:{local:%M %p}"


def _render(name: str, context: dict[str, Any]) -> tuple[str, str] | None:
    """
    Renders the HTML and the text version of an email. Returns None (logged) if that fails.

    Args:
        name: The name that both template files start with.
    """
    if not jinja_env:  # Check if Jinja2 setup failed earlier
        log.error("Cannot generate email content: Jinja2 environment not initialized.")
        return None
    try:
        return (
            jinja_env.get_template(f"{name}.html").render(context),
            jinja_env.get_template(f"{name}.txt").render(context),
        )
    except TemplateNotFound as e:
        log.error(f"Jinja2 template '{e.name}' not found in {TEMPLATE_DIR}")
    except TemplateSyntaxError as e:
        log.error(f"Jinja2 template syntax error in '{e.name}': {e} (Line: {e.lineno})")
    except Exception as e:
        # Catch other potential rendering errors (e.g., UndefinedError)
        log.exception(f"Error rendering Jinja2 template '{name}': {e}")
    return None


def _describe_section(opening: dict[str, Any]) -> dict[str, Any]:
    """What the templates show of an opening. Details that are missing are left out."""
    seats = opening["open_seats"]
    course_code = _one_line(opening["course_code"])
    location = _one_line(opening.get("location"))
    details = [
        _one_line(opening.get("teacher")),
        _one_line(opening.get("schedule")),
        location,
        # The location can say so already
        "Online"
        if opening.get("is_online") and "online" not in location.lower()
        else "",
    ]
    return {
        "course_code": course_code,
        "term": _one_line(opening["term_name"]),
        "name": _one_line(opening["section_display"]),
        "seats": f"{seats} seat{'' if seats == 1 else 's'}",
        "details": [detail for detail in details if detail],
        "url": _mytimetable_url(opening["term_id"], course_code),
    }


def create_seat_alert(
    openings: list[dict[str, Any]], stop_url: str | None, checked_at: datetime
) -> tuple[str, str, str] | None:
    """
    Generates the subject, HTML body and plain-text body for one or more openings.

    Args:
        openings: One dict per section, with term_id, term_name, course_code,
                  section_display and open_seats, and if known teacher, schedule,
                  location and is_online.
        stop_url: The page where the recipient can stop all their alerts.
        checked_at: When the seats were seen. It is in the subject, so that mail apps
                    don't put a later alert for the same section in the same thread.

    Returns:
        A tuple containing (subject, html_body, text_body) if successful, otherwise None.
    """
    sections = [_describe_section(opening) for opening in openings]
    if len(sections) == 1:
        [section] = sections
        section["details"].insert(0, section["term"])
        template = ALERT_TEMPLATE
        context = {"section": section}
        # The essentials first: phones show about 35 characters
        what = f"{section['course_code']} {section['name']}: {section['seats']} open"
    else:
        courses = _group_by_course(sections)
        template = COMBINED_ALERT_TEMPLATE
        context = {"sections": sections, "courses": courses}
        # The same course can be open in two terms
        codes = list(dict.fromkeys(course["course_code"] for course in courses))
        where = " and ".join(codes[:2])
        if len(codes) > 2:
            where = f"{codes[0]}, {codes[1]} and {len(codes) - 2} more"
        what = f"{len(sections)} sections open in {where}"

    subject = f"{what} ({_toronto_time(checked_at)})"
    bodies = _render(template, {**context, "subject": subject, "stop_url": stop_url})
    return (subject, *bodies) if bodies else None


def _group_by_course(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Groups the sections of an alert by course and term, which the URL stands for."""
    courses: dict[str, dict[str, Any]] = {}
    for position, section in enumerate(sections):
        course = courses.setdefault(
            section["url"],
            {
                "course_code": section["course_code"],
                "term": section["term"],
                "url": section["url"],
                "detailed": [],
                "brief": [],
            },
        )
        is_detailed = position < MAX_DETAILED_SECTIONS
        course["detailed" if is_detailed else "brief"].append(section)
    return list(courses.values())


def create_auth_email(
    auth_code: str, magic_link_url: str
) -> tuple[str, str, str] | None:
    """Generates the subject, HTML body and plain-text body for the auth email."""
    # The dashboard counts these emails by this exact subject (CODE_SUBJECT)
    subject = "Your Universeaty Access Code"
    bodies = _render(
        AUTH_TEMPLATE,
        {
            "subject": subject,
            "auth_code": auth_code,
            "magic_link_url": magic_link_url,
            "minutes": AUTH_TOKEN_EXPIRY_MINUTES,
        },
    )
    return (subject, *bodies) if bodies else None


def send_auth_email(email_address: str, auth_code: str, magic_link_url: str) -> bool:
    """Sends the authentication email with OTP and Magic Link."""
    email_content = create_auth_email(auth_code, magic_link_url)
    if not email_content:
        return False

    subject, html_body, text_body = email_content
    return send_email(email_address, subject, html_body, text_body)


def _from_header(sender: str) -> str:
    return f"Universeaty Alerts <{sender}>"


def _prepare_message(
    email_address: str,
    subject: str,
    html_body: str,
    text_body: str,
    headers: dict[str, str] | None = None,
) -> EmailMessage | None:
    """
    Validates inputs and builds the EmailMessage to send.
    Raises EmailRecipientInvalidError for a malformed recipient address.
    Returns None (logged) for other precondition failures.
    """
    if not EMAIL_PASSWORD or not EMAIL_SENDER:
        log.error(
            "Email sender or password not configured (via config). Cannot send email."
        )
        return None
    # Consistent with api.py
    if not re.match(
        r"^[a-zA-Z0-9._%+-]+@(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}$",
        email_address,
    ):
        log.error(f"Invalid recipient email format passed to send: {email_address}")
        # This ideally shouldn't happen if API validation is working.
        # We could raise EmailRecipientInvalidError here too, but the SMTP check is more definitive.
        raise EmailRecipientInvalidError(
            email_address, "Locally identified as invalid format before SMTP."
        )
    if not html_body or not text_body:
        log.error(
            f"Cannot send email to {email_address}, HTML or text body is empty (template rendering failed?)."
        )
        return None

    em = EmailMessage()
    em["From"] = _from_header(EMAIL_SENDER)  # replaced if another provider sends it
    em["To"] = email_address
    em["Subject"] = subject
    if EMAIL_REPLY_TO:
        em["Reply-To"] = EMAIL_REPLY_TO
    # Set the plain-text part first: this also adds the top-level MIME-Version header,
    # which add_alternative() alone omits. Both help keep mail out of spam folders.
    em.set_content(text_body)
    em.add_alternative(html_body, subtype="html")
    for name, value in (headers or {}).items():
        em[name] = _UnwrappedHeader(name, value)
    return em


class _OutcomeTracking:
    """
    Makes an SMTP connection remember whether a complete message was handed over
    without the server's verdict on it arriving.
    """

    outcome_unknown = False

    def send(self, s):
        super().send(s)
        # smtplib passes commands as str and only the message itself as bytes
        if isinstance(s, bytes):
            self.outcome_unknown = True

    def getreply(self):
        reply = super().getreply()
        self.outcome_unknown = False
        return reply


class _TlsConnection(_OutcomeTracking, smtplib.SMTP_SSL):
    pass


class _StartTlsConnection(_OutcomeTracking, smtplib.SMTP):
    pass


def _open_connection(provider: _Provider) -> smtplib.SMTP:
    """Opens and authenticates a new encrypted connection to the provider."""
    context = ssl.create_default_context()
    if provider.implicit_tls:
        smtp = _TlsConnection(
            provider.host,
            provider.port,
            timeout=SMTP_CONNECT_TIMEOUT_SECONDS,
            context=context,
        )
    else:
        smtp = _StartTlsConnection(
            provider.host, provider.port, timeout=SMTP_CONNECT_TIMEOUT_SECONDS
        )
    try:
        if not provider.implicit_tls:
            # Raises if the server doesn't offer it, so the login is never sent in clear
            smtp.starttls(context=context)
        smtp.login(provider.username, provider.password)
    except Exception:
        smtp.close()
        raise
    return smtp


def _is_clearly_bad_recipient(error: str) -> bool:
    """
    Whether a 5xx reply is certainly about the recipient's address, and not about
    our sender address, quota, account or content. Providers use the same basic
    codes (550, 553...) for all of these. When in doubt the answer is no, because
    yes permanently fails the user's watch.
    """
    text = error.lower()
    enhanced_code = re.search(r"\b5\.\d{1,3}\.\d{1,3}\b", text)
    if enhanced_code:
        if enhanced_code.group() == "5.2.1":
            # Gmail also uses this one for mailboxes that get too much email
            return re.search(r"inactive|disabled", text) is not None
        # RFC 3463: bad mailbox, bad domain, bad syntax, moved, no mail accepted
        return enhanced_code.group() in {"5.1.1", "5.1.2", "5.1.3", "5.1.6", "5.1.10"}
    if re.search(
        r"sender|from|quota|limit|credit|suspend|polic|spam|block|auth|configuration",
        text,
    ):
        return False
    return any(
        phrase in text
        for phrase in (
            "user unknown",
            "unknown user",
            "no such user",
            "does not exist",
            "invalid recipient",
            "invalid mailbox",
            "mailbox not found",
        )
    )


def _is_sending_limit(error: str) -> bool:
    """
    Whether a reply says that our account can't send more for now, for example
    Gmail's "550-5.4.5 Daily user sending limit exceeded" or Resend's "You have
    exceeded your monthly email sending quota". A full mailbox ("over quota") or
    sending too fast is something else.
    """
    return (
        re.search(r"\b5\.4\.5\b|\b(daily|monthly)\b.*\b(limit|quota)\b", error.lower())
        is not None
    )


def _perform_smtp_send(
    smtp: smtplib.SMTP,
    provider: _Provider,
    email_address: str,
    em: EmailMessage,
    subject: str,
) -> bool:
    """
    Sends a prepared message over the provider's already-connected SMTP session.
    Returns True if successful.
    Raises EmailRecipientInvalidError for permanent recipient errors.
    Returns False for other transient/non-recipient-permanent send failures.
    """
    em.replace_header("From", _from_header(provider.sender))
    try:
        smtp.sendmail(provider.sender, email_address, em.as_string())
        log.info(
            f"HTML Email successfully sent to {email_address} with subject '{subject}' via {provider.name}"
        )
        return True
    except smtplib.SMTPAuthenticationError:
        log.error(
            f"SMTP Authentication Error for {provider.sender} via {provider.name}. Check email/password (App Password?)."
        )
        # This is a system-level issue, not recipient-specific.
        # raise NotificationSystemError("SMTP Authentication Failed", original_exception=e) # Option
        return False  # Let client retry this request, hoping auth gets fixed.
    except smtplib.SMTPRecipientsRefused as e:
        # e.recipients is a dict: {recipient: (code, msg_bytes)}
        error_for_target_recipient = e.recipients.get(email_address)
        if error_for_target_recipient:
            code, msg_bytes = error_for_target_recipient
            # Clean the message string here by replacing newlines and stripping whitespace
            msg_str = (
                msg_bytes.decode("utf-8", errors="replace").replace("\n", " ").strip()
            )
            # 5xx codes are permanent errors
            if 500 <= code < 600 and _is_clearly_bad_recipient(msg_str):
                log.error(
                    f"Permanent SMTP error {code} (RecipientsRefused) from {provider.name} for recipient {email_address}: {msg_str}"
                )
                # Pass the combined code and cleaned message string
                raise EmailRecipientInvalidError(
                    email_address, f"{code} {msg_str}", original_exception=e
                ) from e
            else:  # Non-permanent error, or not about our recipient
                if _is_sending_limit(msg_str):
                    provider.circuit.record_sending_limit()
                log.warning(
                    f"SMTP error {code} (RecipientsRefused) from {provider.name} for recipient {email_address}: {msg_str}. Will retry."
                )
        else:  # Error occurred but not for our specific recipient
            log.error(
                f"SMTPRecipientsRefused for {email_address}, but target not in errors: {e.recipients}"
            )
        return False
    except smtplib.SMTPSenderRefused as e:
        # Clean the message string here by replacing newlines and stripping whitespace
        msg_str = (
            (
                e.smtp_error.decode("utf-8", errors="replace")
                if isinstance(e.smtp_error, bytes)
                else str(e.smtp_error)
            )
            .replace("\n", " ")
            .strip()
        )
        log.error(
            f"SMTP Sender {e.sender} refused by {provider.name} with code {e.smtp_code}: {msg_str}. System issue, request will retry."
        )
        if _is_sending_limit(msg_str):
            provider.circuit.record_sending_limit()
        # raise NotificationSystemError(f"Sender {e.sender} refused: {e.smtp_code} {msg_str}", original_exception=e) # Option
        return False
    except smtplib.SMTPDataError as e:
        # Problem transmitting message data. e.smtp_code, e.smtp_error
        # Clean the message string here by replacing newlines and stripping whitespace
        msg_str = (
            (
                e.smtp_error.decode("utf-8", errors="replace")
                if isinstance(e.smtp_error, bytes)
                else str(e.smtp_error)
            )
            .replace("\n", " ")
            .strip()
        )
        if 500 <= e.smtp_code < 600:  # Permanent error
            # Check if this is the "553 5.1.3 The recipient address..." error or similar.
            # The basic code isn't enough: 550 is also used for our own sending limit.
            if _is_clearly_bad_recipient(msg_str):
                log.error(
                    f"Permanent SMTP data error {e.smtp_code} from {provider.name} likely due to invalid recipient {email_address}: {msg_str}"
                )
                # Pass the combined code and cleaned message string
                raise EmailRecipientInvalidError(
                    email_address, f"{e.smtp_code} {msg_str}", original_exception=e
                ) from e
            else:
                # Other permanent data error (e.g., message rejected as spam, policy violation)
                log.error(
                    f"Permanent SMTP data error {e.smtp_code} from {provider.name} sending to {email_address}: {msg_str}. Request will remain pending for retry."
                )
        else:  # Non-permanent data error (e.g., 4xx codes)
            log.warning(
                f"Temporary SMTP data error {e.smtp_code} from {provider.name} sending to {email_address}: {msg_str}. Will retry."
            )
        if _is_sending_limit(msg_str):
            provider.circuit.record_sending_limit()
        return False  # Default to retry unless EmailRecipientInvalidError was raised
    except smtplib.SMTPException as e:  # Catch-all for other smtplib errors
        log.error(
            f"Generic SMTPException sending email to {email_address} via {provider.name}: {e}"
        )
        return False
    except Exception as e:  # Non-SMTP exceptions (network issues, etc.)
        log.exception(
            f"An unexpected non-SMTP error occurred during email sending to {email_address} via {provider.name}: {e}"
        )
        return False


def send_email(
    email_address: str,
    subject: str,
    html_body: str,
    text_body: str,
    headers: dict[str, str] | None = None,
) -> bool:
    """
    Sends a single HTML email using a new, one-shot SMTP connection.
    Intended for low-volume, latency-sensitive sends (e.g. auth emails) where
    connection reuse isn't worthwhile. These may use the part of a
    provider's daily limit that is kept free for them. High-volume notification
    sends should use PersistentSmtpSender instead.

    Returns True if successful.
    Raises EmailRecipientInvalidError for permanent recipient errors.
    Returns False for other transient/non-recipient-permanent send failures
    (including when the circuit breaker is open).
    """
    em = _prepare_message(email_address, subject, html_body, text_body, headers)
    if em is None:
        return False

    sender = PersistentSmtpSender()
    try:
        return sender._deliver(email_address, em, subject, is_alert=False)
    finally:
        sender.close()


class PersistentSmtpSender:
    """
    Holds a reusable SMTP connection per provider for one worker thread, sending many
    emails without reconnecting (and re-doing DNS + TLS + login) for each one.
    Reconnects transparently on failure or once the connection ages out.

    Not thread-safe by design — one instance per worker thread, never shared.
    """

    def __init__(self):
        # Each provider's open connection and when it was opened
        self._connections: dict[_Provider, tuple[smtplib.SMTP, float]] = {}

    def _ensure_connection(self, provider: _Provider) -> smtplib.SMTP:
        if provider in self._connections:
            smtp, connected_at = self._connections[provider]
            try:
                if time.monotonic() - connected_at > SMTP_CONNECTION_MAX_AGE_SECONDS:
                    raise smtplib.SMTPServerDisconnected("Connection is too old")
                # Cheap health check before reusing a possibly-idle connection.
                status = smtp.noop()[0]
                if status != 250:
                    raise smtplib.SMTPServerDisconnected(f"NOOP returned {status}")
                return smtp
            except Exception:
                self._close(provider)

        smtp = _open_connection(provider)
        self._connections[provider] = (smtp, time.monotonic())
        return smtp

    def _close(self, provider: _Provider):
        connection = self._connections.pop(provider, None)
        if connection is not None:
            try:
                connection[0].quit()
            except Exception:
                pass

    def _deliver(
        self, email_address: str, em: EmailMessage, subject: str, is_alert: bool
    ) -> bool:
        """
        Tries each provider in turn until one accepts the message. Alerts leave the
        part of each daily limit unused that is kept for access codes.
        """
        return any(
            self._send_through(provider, email_address, em, subject, is_alert)
            for provider in _providers
        )

    def _send_through(
        self,
        provider: _Provider,
        email_address: str,
        em: EmailMessage,
        subject: str,
        is_alert: bool,
    ) -> bool:
        if provider.circuit.is_open():
            log.warning(
                f"SMTP circuit breaker for {provider.name} is open; not using it for {email_address}."
            )
            return False

        reservation = None
        if provider.quota is not None:
            reservation = provider.quota.reserve(
                provider.auth_reserve if is_alert else 0
            )
            if reservation is None:
                log.info(
                    f"No daily quota left on {provider.name} for the email to {email_address}."
                )
                return False

        provider.rate_limiter.acquire()

        smtp = None
        result = False
        try:
            try:
                smtp = self._ensure_connection(provider)
            except Exception as e:
                log.error(f"Failed to connect/authenticate to {provider.name}: {e}")
            else:
                # Raises for a permanent per-recipient failure, which isn't an SMTP
                # health signal; the connection itself is still fine to reuse.
                result = _perform_smtp_send(smtp, provider, email_address, em, subject)
        finally:
            outcome_unknown = smtp is not None and smtp.outcome_unknown
            if reservation is not None and not result and not outcome_unknown:
                provider.quota.release(reservation)

        if result:
            provider.circuit.record_success()
            if provider.quota is None:
                _record_daily_send()
            return True

        if outcome_unknown:
            # A possible duplicate is better than a lost seat alert or access code.
            log.warning(
                f"Lost the connection to {provider.name} before it confirmed the email to {email_address}. "
                f"Treating it as not sent, so it may arrive twice."
            )
        provider.circuit.record_failure()
        # Don't trust the connection's state after a transient failure; force
        # a reconnect on the next send rather than risk reusing a broken socket.
        self._close(provider)
        return False

    def send(
        self,
        email_address: str,
        subject: str,
        html_body: str,
        text_body: str,
        headers: dict[str, str] | None = None,
    ) -> bool:
        """
        Sends one email over the reused connections, reconnecting as needed.
        Returns True if successful.
        Raises EmailRecipientInvalidError for permanent recipient errors.
        Returns False for other transient/non-recipient-permanent send failures
        (including when the circuit breaker is open).
        """
        em = _prepare_message(email_address, subject, html_body, text_body, headers)
        if em is None:
            return False
        return self._deliver(email_address, em, subject, is_alert=True)

    def close(self):
        """Closes the underlying connections, if open. Call on worker shutdown."""
        for provider in list(self._connections):
            self._close(provider)
