# src/timetable_checker/phone_numbers.py
"""Canadian phone numbers: reading them and hiding them."""

import re

# Canadian geographic area codes in service, plus the approved ones that start later
# (273 in 2027, 568 and 851 in 2028). +1 is shared with the US and the Caribbean, where
# texts cost more and need registration, so the area code has to be checked.
# Source: https://reports.nanpa.com/public/npa_report.csv, December 2026
CANADIAN_AREA_CODES = frozenset(
    """
    204 226 236 249 250 257 263 273 289 306 343 354 365 367 368 382 403 416 418 428
    431 437 438 450 468 474 506 514 519 548 568 579 581 584 587 604 613 639 647 672
    683 705 709 742 753 778 780 782 807 819 825 851 867 873 879 902 905 942
    """.split()
)


def normalize_canadian_number(raw: object) -> str | None:
    """
    Returns a phone number in E.164 form ("+14165550123"), or None if it isn't a
    possible Canadian number. Accepts the usual ways to write one.
    """
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9+().\-\s]{10,30}", raw):
        return None
    match = re.fullmatch(r"(?:\+?1)?([0-9]{10})", re.sub(r"[().\-\s]", "", raw))
    if not match:
        return None
    number = match[1]
    # The exchange (middle three digits) never starts with 0 or 1 and is never N11
    if number[:3] not in CANADIAN_AREA_CODES or not re.match(
        r"[2-9](?!11)[0-9]{2}", number[3:]
    ):
        return None
    return f"+1{number}"


def mask_number(phone: str) -> str:
    """A phone number for the logs."""
    return f"***{phone[-2:]}"


def describe_contacts(email: str | None, phone: str | None) -> str:
    """Who a watch is for, for the logs."""
    return " + ".join(filter(None, [email, phone and mask_number(phone)]))
