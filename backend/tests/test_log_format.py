"""The log: text from visitors must not be able to add lines or control characters."""

import io
import logging
import re
import sys
import unicodedata
from unittest.mock import patch
from urllib.parse import quote

import pytest

from timetable_checker import api, logging_config
from timetable_checker.config import LOG_DATE_FORMAT, LOG_FORMAT

from .alert_helpers import make_client

ENTRY_RE = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d - [A-Z]+ - \S+:\d+ - .+? - ")
FAKE = "2027-01-01 10:00:00 - ERROR - timetable_checker.api:1 - Main - made up"
LINE_ENDS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
BIDI = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
UNSAFE = LINE_ENDS + "\x00\x08\t\x1b\x7f\x80\x9b\x9f" + BIDI + "\ud800"
each_unsafe = pytest.mark.parametrize("char", UNSAFE, ids=lambda c: f"U+{ord(c):04X}")


@pytest.fixture
def http(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "client", make_client(tmp_path, {}))
    monkeypatch.setattr(api, "EMAIL_SENDER", "us@example.com")
    monkeypatch.setattr(api, "EMAIL_PASSWORD", "password")
    monkeypatch.setattr(api.limiter, "enabled", False)
    return api.app.test_client()


@pytest.fixture
def log_file(http, tmp_path, monkeypatch):
    """The log file as the backend sets it up, once the client is made."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    root.handlers.clear()
    path = tmp_path / "app.log"
    monkeypatch.setattr(logging_config, "LOG_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(logging_config, "LOG_FILE_PATH", str(path))
    logging_config.setup_logging()
    path.write_text("")  # without the lines about logging itself
    yield path
    for handler in root.handlers:
        handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)


def read_lines(log_file):
    """The lines of the log. Fails if anything in it could pass for a line break."""
    text = log_file.read_bytes().decode()
    lines = text.split("\n")
    assert lines.pop() == ""
    assert lines == text.splitlines()
    assert not set(text) & (set(UNSAFE) - {"\n"})
    return lines


def messages(log_file):
    """The messages of a log without tracebacks."""
    lines = read_lines(log_file)
    assert all(ENTRY_RE.match(line) for line in lines)
    return [ENTRY_RE.sub("", line, count=1) for line in lines]


def escaped(char):
    return char.encode("unicode_escape").decode()


def format_record(msg, formatter=logging_config.SafeFormatter, **values):
    record = logging.LogRecord("name", logging.INFO, "", 1, msg, (), None)
    vars(record).update(values)
    return formatter(LOG_FORMAT, LOG_DATE_FORMAT).format(record)


def watch_body(term_id):
    return {
        "email": "student@example.com",
        "term_id": term_id,
        "course_code": "MATH 1ZA3",
        "section_key": "1",
    }


# --- Requests ---


@each_unsafe
def test_path(log_file, http, char):
    path = "/a" + quote(char + FAKE, errors="surrogatepass")
    assert http.get(path).status_code == 404
    start, not_found, end = messages(log_file)
    assert start.startswith("Request Start: GET /a")
    assert not_found.startswith("Returning 404 Not Found for /a")
    assert end.startswith("Request End: GET /a") and " - Status: 404 - " in end
    if char != "\ud800":  # can't be in a path
        assert f"/a{escaped(char)}{FAKE}" in start


@each_unsafe
def test_query_string(log_file, http, char):
    value = quote(char + FAKE, errors="surrogatepass")
    http.get(f"/health?{value}={value}")
    http.post(f"{api.STOP_ENDPOINT_PATH}?token={value}")
    assert not [m for m in messages(log_file) if m.startswith("made up")]
    assert sum(m.startswith("Request ") for m in messages(log_file)) == 4


@each_unsafe
def test_header(log_file, http, char):
    # Headers are given to the app as Latin-1
    value = f"a{char}{FAKE}".encode(errors="surrogatepass").decode("latin-1")
    http.get("/terms", environ_overrides={"HTTP_X_FORWARDED_FOR": value})
    start, end = messages(log_file)
    assert start.startswith("Request Start: GET /terms from a")
    assert end.startswith("Request End: GET /terms from a")


@each_unsafe
def test_json_value(log_file, http, char):
    body = watch_body(f"1{char}{FAKE}")
    assert http.post("/watch", json=body).status_code == 400
    _, problem, _ = messages(log_file)
    assert problem.endswith(f"Term ID: 1{escaped(char)}{FAKE}")


@each_unsafe
def test_exception(log_file, http, char):
    text = f"a{char}{FAKE}{char}"
    with patch.object(api.client, "get_terms", side_effect=ValueError(text)):
        assert http.get("/terms").status_code == 500
    lines = read_lines(log_file)
    entries = [line for line in lines if ENTRY_RE.match(line)]
    assert ["Request Start" in e for e in entries] == [True, False, False]
    assert all(line.startswith("| ") for line in lines if line not in entries)
    assert "| Traceback (most recent call last):" in lines
    # Also for a reader that ignores spaces at the start, like the live log does
    assert sum(bool(ENTRY_RE.match(line.strip())) for line in lines) == 3


def test_long_values_keep_the_end_of_the_line(log_file, http):
    http.get("/" + "a" * 200_000)
    body = watch_body("\n" * 1_000_000)
    assert http.post("/watch", json=body).status_code == 400
    lines = messages(log_file)
    assert len(lines) == 6
    assert " - Status: 404 - Duration: " in lines[2][-100:]
    assert "exceeds limit" in lines[4]
    assert log_file.stat().st_size < 30_000


def test_console_is_the_same(log_file, http):
    (console,) = [
        h for h in logging.getLogger().handlers if type(h) is logging.StreamHandler
    ]
    console.setStream(io.StringIO())
    http.get("/a%0A" + quote(FAKE))
    assert console.stream.getvalue() == log_file.read_text()


# --- The formatter ---


def test_every_unsafe_character_is_escaped():
    for char in map(chr, range(sys.maxunicode + 1)):
        unsafe = (
            len(f"a{char}b".splitlines()) > 1
            or unicodedata.category(char) in ("Cc", "Cs")
            or char in BIDI
        )
        assert bool(logging_config.UNSAFE_RE.match(char)) == unsafe, ascii(char)


@pytest.mark.parametrize(
    "message",
    [
        "Watch Checker: Finished check cycle. (Took 28.50s)",
        "Émilie Côté – Théâtre « à côté » 数学 العربية 👩‍🎓",
        r"C:\new\x1b 100% 'quoted' - \u2028",
        "a" * 1800,
        "",
    ],
)
def test_ordinary_messages_stay_the_same(message):
    assert format_record(message) == format_record(message, logging.Formatter)


def test_chained_exceptions_and_stack_stay_readable():
    try:
        try:
            raise KeyError("first")
        except KeyError as e:
            raise ValueError(f"second\n{FAKE}") from e
    except ValueError:
        exc_info = sys.exc_info()
    stack = f"Stack (most recent call last):\n  here\r{FAKE}\n{FAKE}"
    plain = format_record("Failed", logging.Formatter, exc_info=exc_info)
    line, *rest = format_record("Failed", exc_info=exc_info, stack_info=stack).split(
        "\n"
    )
    assert line.endswith(" - Failed")
    assert rest == [f"| {part}" for part in plain.split("\n")[1:]] + [
        "| Stack (most recent call last):",
        rf"|   here\r{FAKE}",
        f"| {FAKE}",
    ]


def test_traceback_that_another_formatter_already_made():
    lines = format_record("Failed", exc_text=f"Traceback\n{FAKE}").split("\n")
    assert lines[1:] == ["| Traceback", f"| {FAKE}"]


def test_long_traceback_is_shortened():
    text = format_record("Failed", exc_text="Traceback\n" + "\n" * 10**6 + "the end")
    assert len(text) < 4 * logging_config.MAX_TRACEBACK_LENGTH
    assert text.split("\n")[1] == "| Traceback" and text.endswith("| the end")
