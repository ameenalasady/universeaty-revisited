# dashboard/backend/app/utils/privacy.py
import re

# A Canadian or US number in any usual spelling. The main backend never logs a full one,
# so this is a second lock.
PHONE_RE = re.compile(
    r"(?<![\w.])(?:\+?1[-. ]?)?(?:\([2-9]\d\d\)|[2-9]\d\d)[-. ]?[2-9]\d\d[-. ]?\d\d(\d\d)(?!\w)"
)


def mask_phones(text):
    """Leaves only the last two digits of phone numbers, like the main backend does."""
    return PHONE_RE.sub(r"***\1", text)
