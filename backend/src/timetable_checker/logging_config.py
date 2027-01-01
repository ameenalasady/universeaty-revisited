import logging
import logging.handlers
import os
import re
import sys

# --- Import Configuration First ---
from .config import (
    BACKUP_COUNT,
    LOG_DATE_FORMAT,
    LOG_DIRECTORY,
    LOG_FILE_PATH,
    LOG_FORMAT,
    LOG_LEVEL,
    MAX_LOG_SIZE_BYTES,
)

# Far longer than any normal line. Longer ones lose their middle, as the dashboard reads
# the start and the end of a message.
MAX_LINE_LENGTH = 2000
MAX_TRACEBACK_LENGTH = 20_000

# Everything that str.splitlines() or a terminal could take for a line break, other
# control characters, the characters that change the direction of text, and surrogates,
# which can't be written as UTF-8
UNSAFE_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]"
)


def _escape(text: str) -> str:
    """Shows unsafe characters the way Python writes them, like \\n or \\x1b."""
    return UNSAFE_RE.sub(lambda m: m[0].encode("unicode_escape").decode(), text)


def _shorten(text: str, limit: int) -> str:
    """Leaves out the middle of a text that is too long."""
    if len(text) <= limit:
        return text
    end = limit // 4
    left_out = len(text) - limit
    return f"{text[: limit - end]}[... {left_out} characters ...]{text[-end:]}"


class SafeFormatter(logging.Formatter):
    """
    Keeps every message on one line, so that text from visitors can't pass for other log
    entries. Only tracebacks have more lines, and each of those starts with "| ".
    """

    def formatMessage(self, record):
        return _escape(_shorten(super().formatMessage(record), MAX_LINE_LENGTH))

    def format(self, record):
        # The message has no line breaks left, so a traceback or stack follows the first
        line, line_break, details = super().format(record).partition("\n")
        if not line_break:
            return line
        details = _shorten(details, MAX_TRACEBACK_LENGTH)
        return "\n".join([line, *(f"| {_escape(d)}" for d in details.split("\n"))])


def setup_logging():
    """
    Configures centralized logging for the application.

    Sets up logging to:
    1. A rotating file (`logs/timetable_checker.log`) with size limits and backups.
    2. The console (stderr).

    This function configures the root logger, so any logger obtained via
    `logging.getLogger()` will inherit this configuration. It ensures that
    handlers are not added multiple times if called again.

    Note: The logging levels set here (LOG_LEVEL) define the *initial* state.
    Levels can be changed dynamically at runtime via the /log/level API endpoint
    (if the API is running).
    """
    try:
        # Use LOG_DIRECTORY which should be an absolute path from config
        os.makedirs(LOG_DIRECTORY, exist_ok=True)
    except OSError as e:
        print(f"Error creating log directory '{LOG_DIRECTORY}': {e}", file=sys.stderr)
        # Depending on severity, you might want to exit or handle differently
        # For now, we'll proceed, and file logging might fail gracefully later.

    # Get the root logger
    root_logger = logging.getLogger()

    # Prevent adding handlers multiple times (e.g., if this function is called again)
    if root_logger.hasHandlers():
        # If handlers are already configured, assume setup is complete or being handled elsewhere.
        # You could add more sophisticated checks here if needed.
        print(
            "Logger already has handlers. Skipping setup.", file=sys.stderr
        )  # Use print for bootstrap logging issues
        return

    root_logger.setLevel(LOG_LEVEL)

    formatter = SafeFormatter(fmt=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    # --- File Handler (Rotating) ---
    try:
        file_handler = logging.handlers.RotatingFileHandler(
            filename=LOG_FILE_PATH,
            maxBytes=MAX_LOG_SIZE_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",  # Good practice to specify encoding
        )
        file_handler.setLevel(LOG_LEVEL)
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)
        print(
            f"File logging configured: {LOG_FILE_PATH}", file=sys.stderr
        )  # Initial confirmation
    except Exception as e:
        # Log error related to file handler setup to stderr as logging might not be fully working yet
        print(f"Error setting up file logging handler: {e}", file=sys.stderr)

    # --- Console Handler ---
    try:
        console_handler = logging.StreamHandler(sys.stderr)  # Log to standard error
        console_handler.setLevel(LOG_LEVEL)
        console_handler.setFormatter(formatter)
        root_logger.addHandler(console_handler)
        print(
            f"Console logging configured. Level: {logging.getLevelName(LOG_LEVEL)}",
            file=sys.stderr,
        )
    except Exception as e:
        print(f"Error setting up console logging handler: {e}", file=sys.stderr)

    # Initial log message to confirm setup went through the logger itself
    initial_log = logging.getLogger(__name__)
    initial_log.info(
        f"Logging initialized. Level: {logging.getLevelName(LOG_LEVEL)}. Outputting to console and file: {LOG_FILE_PATH}"
    )
    initial_log.info(
        f"Log rotation: Max size={MAX_LOG_SIZE_BYTES / 1024 / 1024:.1f}MB, Backups={BACKUP_COUNT}"
    )


# --- Execute the setup when this module is imported ---
setup_logging()
