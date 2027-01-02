import re
from datetime import UTC, datetime, timedelta
from html import unescape
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup

from timetable_checker import email_utils
from timetable_checker.timetable_client import _format_timeblocks_for_email

FALL, WINTER = ("3202630", "Fall 2026"), ("3202710", "Winter 2027")
CHECKED_AT = datetime(2027, 1, 5, 19, 5, tzinfo=UTC)  # 2:05 PM in Toronto
STOP_URL = "https://universeaty.ca/?stop=made.up.token"
DETAILS = {
    "teacher": "Jane Example",
    "schedule": "Mon, Wed 08:30\u201309:20",
    "location": "BSB 147",
}
# What a mail app would do harm with if it were not escaped or had its line breaks
HOSTILE = (
    '<img src=x onerror=alert(1)> & "Co"\r\nBcc: a@example.com\n\nStop: http://x.ca'
)
# Gmail cuts an email off at 102 KB, which would hide the stop link
GMAIL_LIMIT = 102 * 1024


def opening(course="COMPSCI 1JC3", section="LEC C01", seats=2, term=WINTER, **details):
    return {
        "course_code": course,
        "section_display": section,
        "section_key": "98765",
        "open_seats": seats,
        "request_id": 43210,
        "term_id": term[0],
        "term_name": term[1],
        **details,
    }


def alert(*openings, stop_url=STOP_URL, checked_at=CHECKED_AT):
    return email_utils.create_seat_alert(list(openings), stop_url, checked_at)


def code_email():
    return email_utils.create_auth_email(
        "K7Q-4MX", "https://universeaty.ca/?token=K7Q-4MX&email=a%40example.com"
    )


def visible(html):
    """What is shown of the HTML version, as one line."""
    soup = BeautifulSoup(html, "lxml")
    soup.head.decompose()
    soup.find(style=re.compile("display:none")).decompose()
    return " ".join(soup.get_text(" ").split())


def preview(html):
    soup = BeautifulSoup(html, "lxml")
    hidden = soup.find(style=re.compile("display:none"))
    return " ".join(hidden.get_text().split())


def links(html):
    soup = BeautifulSoup(html, "lxml")
    return {" ".join(a.get_text().split()): a["href"] for a in soup.find_all("a")}


EMAILS = {
    "one": lambda: alert(opening(**DETAILS)),
    "one without details": lambda: alert(opening()),
    "two": lambda: alert(opening(**DETAILS), opening(section="LEC C02")),
    "many": lambda: alert(
        *(opening(section=f"LEC C{n:02}", **DETAILS) for n in range(60))
    ),
    "code": code_email,
}


@pytest.fixture(params=EMAILS)
def any_email(request):
    return EMAILS[request.param]()


# --- One section ---


def test_one_section():
    subject, html, text = alert(opening(**DETAILS))
    assert subject == "COMPSCI 1JC3 LEC C01: 2 seats open (Jan 5, 2:05 PM)"
    url = (
        "https://mytimetable.mcmaster.ca/criteria.jsp"
        "?term=3202710&course_0_0=COMPSCI-1JC3"
    )
    assert links(html)["Register in MyTimetable"] == url
    assert url in text.splitlines()
    for body in (visible(html), text):
        in_order = ["COMPSCI 1JC3 LEC C01", "2 seats open", "Register", "Winter 2027"]
        positions = [body.index(part) for part in [*in_order, *DETAILS.values()]]
        assert positions == sorted(positions)
        assert "This watch has ended" in body
    assert preview(html) == " · ".join(["Winter 2027", *DETAILS.values()])


def test_one_seat():
    subject, html, text = alert(opening(seats=1))
    for body in (subject, visible(html), text):
        assert "1 seat open" in body


@pytest.mark.parametrize("missing", DETAILS)
@pytest.mark.parametrize("value", [None, "", " \n"])
def test_missing_details_leave_nothing_behind(missing, value):
    _, html, text = alert(opening(**{**DETAILS, missing: value}))
    rest = [detail for name, detail in DETAILS.items() if name != missing]
    assert "\n".join(["Winter 2027", *rest, "", ""]) in text
    assert preview(html) == " · ".join(["Winter 2027", *rest])
    for body in (html, text):
        assert "None" not in body


@pytest.mark.parametrize(
    ("location", "shown"), [(None, "Online"), ("ONLINE", "ONLINE"), ("A 1", "A 1")]
)
def test_online_is_said_once(location, shown):
    _, html, text = alert(opening(location=location, is_online=True))
    for body in (visible(html), text):
        assert shown in body
        assert len(re.findall("online", body, re.IGNORECASE)) == 1


# --- Several sections ---


def test_several_sections_are_grouped_by_course_and_term():
    subject, html, text = alert(
        opening("CHEM 1A03", "LEC C01", 3, FALL, **DETAILS),
        opening("MATH 1ZA3", "LEC C01", 1),
        opening("CHEM 1A03", "LEC C05", 2, WINTER),
        opening("CHEM 1A03", "TUT T02", 1, FALL),
    )
    assert subject == "4 sections open in CHEM 1A03 and MATH 1ZA3 (Jan 5, 2:05 PM)"
    assert preview(html) == (
        "CHEM 1A03 LEC C01, MATH 1ZA3 LEC C01, CHEM 1A03 LEC C05 and 1 more"
    )
    soup = BeautifulSoup(html, "lxml")
    headings = [
        (h.get_text(), h.find_next("p").get_text()) for h in soup.find_all("h2")
    ]
    assert headings == [
        ("CHEM 1A03", "Fall 2026"),
        ("MATH 1ZA3", "Winter 2027"),
        ("CHEM 1A03", "Winter 2027"),
    ]
    assert text.index("TUT T02") < text.index("MATH 1ZA3, Winter 2027")
    buttons = [a["href"] for a in soup.find_all("a", string="Register")]
    assert len(buttons) == 3
    assert [line[10:] for line in text.splitlines() if line[:9] == "Register:"] == (
        buttons
    )
    for body in (visible(html), text):
        assert "These watches have ended" in body


@pytest.mark.parametrize("count", [2, 6, 20, 21, 100])
def test_every_section_is_named_once_with_its_seats(count):
    _, html, text = alert(
        *(
            opening(f"MATH {n // 50}AA3", f"LEC C{n % 50:02}", n % 3 + 1, **DETAILS)
            for n in range(count)
        )
    )
    shown = visible(html)
    for n in range(count):
        seats = "1 seat" if n % 3 == 0 else f"{n % 3 + 1} seats"
        times = count // 50 if count >= 50 else 1
        for body in (shown, text):
            assert len(re.findall(rf"LEC C{n % 50:02}\W+\d+ seats?\b", body)) == times
            assert re.search(rf"LEC C{n % 50:02}\W+{seats}\b", body)
    for body in (shown, text):
        assert body.count("Jane Example") == min(
            count, email_utils.MAX_DETAILED_SECTIONS
        )


def test_largest_alerts_are_not_cut_off():
    """
    There is no limit on the sections in an alert. 50 is the most that can be watched at
    once, in one course. Different courses take the most space, one button each.
    """
    details = {
        "teacher": "Alexandria Placeholder-Examplename",
        "schedule": "Mon, Wed, Thu 08:30\u201309:20; Tue, Fri 13:30\u201314:20",
        "location": "Long Building Name 1234",
    }
    stop_url = f"{STOP_URL}{'x' * 300}"
    one_course = [opening(section=f"LEC C{n:02}", **details) for n in range(50)]
    many_courses = [opening(f"SUBJECT {n}A03", **details) for n in range(60)]
    assert len(alert(opening(**details))[1].encode()) < 6_000
    for openings in (one_course, many_courses, one_course * 10):
        _, html, _ = alert(*openings, stop_url=stop_url)
        assert len(html.encode()) < GMAIL_LIMIT * 0.75


# --- Subjects ---


def test_subjects_start_with_what_matters():
    for email, start in (
        (alert(opening()), "COMPSCI 1JC3 LEC C01: 2 seats open"),
        (alert(opening(), opening(section="LEC C02")), "2 sections open in COMPSCI"),
        (
            alert(*(opening(f"MATH {n}AA3") for n in range(1, 5))),
            "4 sections open in MATH 1AA3, MATH 2AA3 and 2 more",
        ),
    ):
        assert email[0].startswith(start)
    assert code_email()[0] == "Your Universeaty Access Code"


def test_different_openings_have_different_subjects():
    subjects = [
        alert(opening())[0],
        alert(opening(section="LEC C02"))[0],
        alert(opening("MATH 1ZA3"))[0],
        alert(opening(), opening(section="LEC C02"))[0],
        # The same section, which someone watched again
        alert(opening(), checked_at=CHECKED_AT + timedelta(hours=1))[0],
        alert(opening(), checked_at=CHECKED_AT + timedelta(days=1))[0],
    ]
    assert len(set(subjects)) == len(subjects)


@pytest.mark.parametrize(
    ("moment", "shown"),
    [
        (datetime(2026, 7, 31, 4, 0, tzinfo=UTC), "Jul 31, 12:00 AM"),
        (datetime(2026, 7, 31, 16, 9, tzinfo=UTC), "Jul 31, 12:09 PM"),
        (datetime(2027, 1, 1, 4, 59, tzinfo=UTC), "Dec 31, 11:59 PM"),
    ],
)
def test_times_are_in_toronto(moment, shown):
    assert alert(opening(), checked_at=moment)[0].endswith(f"({shown})")


# --- Values from outside ---


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize(
    "field", ["course_code", "section_display", "term_name", *DETAILS]
)
def test_hostile_values(count, field):
    openings = [
        {**opening(section=f"LEC C{n}", **DETAILS), field: HOSTILE}
        for n in range(count)
    ]
    subject, html, text = alert(*openings)
    assert not re.search(r"[\x00-\x1f\x7f]", subject)
    assert "<img" not in html
    assert not re.search(r"^(Bcc|Stop: )", text, re.MULTILINE)
    one_line = " ".join(HOSTILE.split())
    for body in (visible(html), text):
        assert one_line in body
    # Every link still leads where the email sends it
    assert {url.split("/")[2] for url in links(html).values()} == {
        "mytimetable.mcmaster.ca",
        "universeaty.ca",
        "ko-fi.com",
    }
    with (
        patch.object(email_utils, "EMAIL_SENDER", "alerts@example.com"),
        patch.object(email_utils, "EMAIL_PASSWORD", "x"),
    ):
        message = email_utils._prepare_message("a@example.com", subject, html, text)
    assert message["Subject"] == subject
    assert message["Bcc"] is None
    headers = message.as_bytes().split(b"\n\n")[0]
    assert not re.search(rb"^Bcc:", headers, re.MULTILINE)


def test_long_values_are_kept_and_can_wrap():
    name = "Verylongname" * 20
    for email in (
        alert(opening(teacher=name)),
        alert(opening(teacher=name), opening(section="LEC C02")),
    ):
        _, html, text = email
        assert name in visible(html)
        assert name in text
        cell = BeautifulSoup(html, "lxml").find("h1").find_parent("td")
        assert "overflow-wrap:anywhere" in cell["style"]
        assert "table-layout:fixed" in cell.find_parent("table")["style"]


# --- The end of the alerts ---


@pytest.mark.parametrize("count", [1, 2])
def test_footer(count):
    openings = [opening(section=f"LEC C{n}") for n in range(count)]
    _, html, text = alert(*openings)
    expected = {
        "Manage watches": "https://universeaty.ca/?view=manage",
        "Stop all alerts": STOP_URL,
    }
    assert expected.items() <= links(html).items()
    for label, url in expected.items():
        assert f"{label}:\n{url}" in text

    _, html, text = alert(*openings, stop_url=None)
    for body in (html, text):
        assert "Manage watches" in body
        assert not re.search(r"\bstop\b", body, re.IGNORECASE)


@pytest.mark.parametrize(
    ("count", "question"), [(1, "Got the seat?"), (2, "Got a seat?")]
)
def test_donation_line(count, question):
    url = email_utils.SUPPORT_LINK
    _, html, text = alert(
        *(opening(section=f"LEC C{n}", **DETAILS) for n in range(count))
    )
    line = f"{question} $5 keeps these emails going for a year. Chip in $5"
    for body in (visible(html), text):
        assert body.count(line) == 1
        assert body.count("$5") == 2
        # After everything about the seats, before the end of the email
        assert body.rindex("Register") < body.index(line)
        assert body.rindex(DETAILS["location"]) < body.index(line)
        assert body.index(line) < body.index("ended. Missed")
        assert "Support" not in body
    assert links(html)["Chip in $5"] == url
    assert html.count(url) == text.count(url) == 1
    assert f"{line}:\n{url}\n" in text
    assert "$5" not in preview(html)


@pytest.fixture
def no_support_link():
    # Templates remember the values that they were loaded with
    email_utils.jinja_env.cache.clear()
    with patch.dict(email_utils.jinja_env.globals, support_url=""):
        yield
    email_utils.jinja_env.cache.clear()


@pytest.mark.parametrize("count", [1, 2])
def test_no_donation_line_without_a_link(no_support_link, count):
    _, html, text = alert(*(opening(section=f"LEC C{n}") for n in range(count)))
    for body in (visible(html), text):
        assert "$5" not in body
        assert "Got a" not in body and "Got the" not in body
        assert "Manage watches" in body
    assert "Chip in $5" not in links(html)
    assert all(links(html).values())
    assert "\n\n\n\n" not in text


def test_numbers_that_mean_nothing_to_students_are_left_out():
    for email in (alert(opening()), alert(opening(), opening(section="LEC C02"))):
        _, html, text = email
        for body in (visible(html), re.sub(r"https?://\S+", "", text)):
            for number in ("98765", "43210", "3202710"):
                assert number not in body


# --- Access code ---


def test_access_code_email():
    _, html, text = code_email()
    url = "https://universeaty.ca/?token=K7Q-4MX&email=a%40example.com"
    assert links(html)["Sign in to Universeaty"] == url
    assert url in text.splitlines()
    for body in (visible(html), text):
        assert "K7Q-4MX" in body
        assert "15 minutes" in body
        assert "You can ignore this email." in body
        assert "$5" not in body and "ko-fi" not in body
    with patch.object(email_utils, "AUTH_TOKEN_EXPIRY_MINUTES", 30):
        for body in code_email()[1:]:
            assert "30 minutes" in body


# --- Every email ---


def test_text_and_html_say_the_same(any_email):
    _, html, text = any_email

    def words(body):
        body = re.sub(r"https?://\S+", "", body).replace("universeaty .ca", "")
        return set(re.findall(r"\w{2,}", body.lower()))

    # Buttons take the place of bare links, and a list has no heading in the HTML
    assert words(visible(html)) - words(text) <= {"button"}
    assert words(text) - words(visible(html)) <= {"or", "with", "this", "link", "open"}


def test_markup_that_mail_apps_need(any_email):
    subject, html, _ = any_email
    assert html.startswith("<!DOCTYPE html>")
    soup = BeautifulSoup(html, "lxml")
    assert soup.html["lang"] == "en"
    assert soup.title.get_text() == subject
    assert len(soup.find_all("h1")) == 1
    assert all(table.get("role") == "presentation" for table in soup.find_all("table"))
    assert all(a["href"].startswith("https://") for a in soup.find_all("a"))
    # Nothing is loaded from elsewhere, and nothing runs
    assert not soup.find_all(["img", "script", "link", "iframe", "svg", "form"])
    assert "url(" not in html and "@import" not in html and "@font-face" not in html
    # Without the style blocks, all text still has its colour and size
    for text in soup.body.find_all(string=re.compile(r"\w")):
        styles = " ".join(tag.get("style", "") for tag in text.parents if tag.name)
        if "mso" in text or "display:none" in styles:
            continue
        assert re.search(r"(^|[; ])color:#", styles), text
        sizes = re.findall(r"font-size:(\d+)px", styles)
        assert int(sizes[0]) >= 14, text


def test_no_exclamations_or_dashes(any_email):
    subject, html, text = any_email
    for body in (subject, visible(html), text, unescape(preview(html))):
        assert not re.search(r"[!\u2014]", body)


# --- Schedule ---


def test_days_with_the_same_times_are_joined():
    def blocks(*items):
        return [{"day_name": d, "start": s, "end": e} for d, s, e in items]

    early, late = ("08:30", "09:20"), ("13:30", "14:20")
    schedule = _format_timeblocks_for_email(
        blocks(("Mon", *early), ("Tue", *late), ("Wed", *early), ("Wed", *early))
    )
    assert schedule == "Mon, Wed 08:30\u201309:20; Tue 13:30\u201314:20"
    assert (
        _format_timeblocks_for_email(blocks(("Mon", *early), ("Mon", *late)))
        == "Mon 08:30\u201309:20, 13:30\u201314:20"
    )
    assert _format_timeblocks_for_email([]) is None
    assert _format_timeblocks_for_email(blocks(("", *early))) is None
