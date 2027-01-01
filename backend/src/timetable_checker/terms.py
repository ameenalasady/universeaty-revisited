# src/timetable_checker/terms.py

"""
Decides when a term is over.

MyTimetable lists terms by name only, without dates, and keeps listing them after they
end, so the end is worked out from the name.
"""

import logging
import re
from datetime import UTC, date, datetime
from functools import cache
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

TORONTO = ZoneInfo("America/Toronto")

# The first day each term counts as finished: (years after the one in its name, month)
_FINISHED_FROM = {
    "winter": (0, 5),
    "spring": (0, 9),
    "summer": (0, 9),
    "spring summer": (0, 9),
    "fall": (1, 1),
    "fall winter": (1, 5),  # named after the year it starts in
}


def _now() -> datetime:
    return datetime.now(UTC)


@cache  # so that a name that isn't understood is logged once, not at every check
def _finished_from(term_name: str) -> date | None:
    """Returns the first day the term is over, or None if its name isn't understood."""
    words = re.findall(r"[^\W\d_]+|\d+", term_name.lower())
    season = " ".join(w for w in words if not w.isdecimal() and w != "term")
    years = [w for w in words if w.isdecimal()]

    if season in _FINISHED_FROM and years and re.fullmatch(r"20\d\d", years[0]):
        year = int(years[0])
        # Only Fall/Winter can name two years: "2026-2027", "2026-27"
        next_year = (str(year + 1), str(year + 1)[2:])
        if len(years) == 1 or (
            season == "fall winter" and len(years) == 2 and years[1] in next_year
        ):
            years_later, month = _FINISHED_FROM[season]
            return date(year + years_later, month, 1)

    log.warning(
        f"Can't tell when term '{term_name}' ends from its name. "
        "Treating it as not finished."
    )
    return None


def is_term_finished(term_name: str) -> bool:
    """
    Tells whether a term is over, going by its name (e.g. "2026 Fall").

    Winter is finished from 1 May, Spring/Summer from 1 September, Fall from 1 January
    and Fall/Winter from 1 May of the next year, in Toronto time. A term whose name isn't
    understood is never finished, so a change in the names can't stop alerts.
    """
    finished_from = _finished_from(term_name)
    return (
        finished_from is not None and _now().astimezone(TORONTO).date() >= finished_from
    )
