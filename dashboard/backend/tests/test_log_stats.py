"""Reading the log: what counts, the 24 hours, and rotation."""

import os

from app.utils.log_stats import LINE_RE, LogReader
from app.utils.log_tailer import tail_log

HOUR = 3600


def check(log, ago=0, groups="9 of 9", courses="316 of 316"):
    log("Watch Checker: Running check cycle...", ago=ago + 30)
    log(
        f"Finished periodic check for watched courses: {groups} groups fetched, "
        f"0 failed, 0 skipped, {courses} courses covered in 28.1s.",
        ago=ago,
    )
    log("Watch Checker: Finished check cycle. (Took 28.50s)", ago=ago)


def read(log):
    return LogReader(str(log.path)).read()


def test_empty_or_missing_log(log):
    assert read(log).last_check is None
    log.path.unlink()
    assert read(log).traffic()["requests"]["total"] == 0


def test_only_the_last_24_hours_count(log):
    for ago in (30 * HOUR, 20 * HOUR, 60):
        check(log, ago)
    stats = read(log)
    assert len(stats.checks) == 2
    assert stats.last_check.courses == 316


def test_the_last_check_is_known_however_old_it_is(log):
    check(log, 50 * HOUR)
    stats = read(log)
    assert not stats.checks and stats.last_check


def test_a_check_that_began_before_the_log_does_not_count_as_failed(log):
    log("Watch Checker: Finished check cycle. (Took 28.50s)")
    assert not read(log).checks


def test_only_new_lines_are_read(log):
    reader = LogReader(str(log.path))
    check(log)
    assert len(reader.read().checks) == 1
    stats = reader.read()
    assert len(stats.checks) == 1
    with log.path.open("a") as f:
        f.write("2027-01-01 10:00:")  # a line that is still being written
    reader.read()
    size = reader._offset
    with log.path.open("a") as f:
        f.write("00 - INFO - x.api:1 - Main - hello\n")
    check(log)
    assert reader.read() is stats
    assert len(stats.checks) == 2
    assert reader._offset > size


def test_rotation(log):
    reader = LogReader(str(log.path))
    check(log, 2 * HOUR)
    reader.read()
    check(log, HOUR)  # written just before the rotation
    os.rename(log.path, f"{log.path}.1")
    log.path.touch()
    assert len(reader.read().checks) == 2
    check(log)
    assert len(reader.read().checks) == 3


def test_older_files_are_read_only_as_far_as_needed(log):
    for number, ago in ((3, 60 * HOUR), (2, 30 * HOUR), (1, 10 * HOUR)):
        check(log, ago)
        os.rename(log.path, f"{log.path}.{number}")
    check(log)
    reader = LogReader(str(log.path))
    files = reader._older_files(reader.read().last_at - 24 * HOUR)
    assert [name[-2:] for name in files] == [".1", ".2"]
    assert len(reader.read().checks) == 2


def test_addresses_requested_from_the_api_are_not_taken_for_messages(log):
    for text in (
        "Text alerts: Twilio balance $999.00, $0.00 of $999.00 counted as spent.",
        "HTML Email successfully sent to a@b.c with subject 'x' via Gmail",
    ):
        log(f"Request Start: GET /{text} from 203.0.113.9", module="api")
        log(text, module="api")
    stats = read(log)
    assert stats.balance is None and not stats.emails


def test_thread_names_with_spaces():
    line = "2027-01-01 10:00:00 - INFO - src.timetable_checker.api:12 - Thread-3 (run) - Hi - there"
    match = LINE_RE.match(line)
    assert (match["module"], match["message"]) == ("api", "Hi - there")


def test_live_log_hides_numbers_and_follows_a_rotation(log):
    log("Somebody entered +1 (416) 555-0123 and 9055550199.")
    lines = tail_log(str(log.path))
    assert "***23 and ***99." in next(lines)
    os.rename(log.path, f"{log.path}.1")
    with open(f"{log.path}.1", "a") as f:
        f.write("last line\n")
    log("first line of the new file")
    assert "last line" in next(lines)
    assert "rotated" in next(lines)
    assert "first line of the new file" in next(lines)
    lines.close()
