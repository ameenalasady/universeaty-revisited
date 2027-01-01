# src/timetable_checker/alert_links.py
"""
Signed "stop these alerts" links for seat alert emails.

The token is a JWT, like the login session, but it can only be used to stop alerts:

- It is signed with a key derived from JWT_SECRET_KEY for this purpose alone. A stop
  token never verifies as a login session, and a login session never verifies here.
- It carries an "aud" claim, which the session check also refuses.
- A JWT payload is readable by anyone, so it holds a keyed hash of the email address
  instead of the address. The server finds the address by hashing the ones it has
  pending watches for (see RequestStorage.stop_pending_watches).
"""

import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import jwt

from .config import JWT_SECRET_KEY, PUBLIC_API_URL, UNIVERSEATY_URL

STOP_AUDIENCE = "universeaty:stop-alerts"

# A year outlasts any watch that existed when the email was sent, because terms leave
# MyTimetable sooner than that. All a leaked link can do is stop alerts, so there is
# little to gain from a shorter life.
STOP_TOKEN_LIFETIME = timedelta(days=365)

STOP_ENDPOINT_PATH = "/alerts/stop"


class StopTokenInvalidError(Exception):
    """The token is malformed, tampered with, or was made for something else."""


class StopTokenExpiredError(StopTokenInvalidError):
    """The token is genuine but too old."""


def _derive_key(purpose: str) -> bytes:
    return hmac.new(JWT_SECRET_KEY.encode(), purpose.encode(), hashlib.sha256).digest()


_SIGNING_KEY = _derive_key("stop-alerts/signing/v1")
_ADDRESS_KEY = _derive_key("stop-alerts/address/v1")


def address_id(email: str) -> str:
    """A stable identifier for an address that can't be turned back into it."""
    normalized = email.strip().lower().encode()
    return hmac.new(_ADDRESS_KEY, normalized, hashlib.sha256).hexdigest()


def create_stop_token(email: str) -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "sub": address_id(email),
            "aud": STOP_AUDIENCE,
            "iat": now,
            "exp": now + STOP_TOKEN_LIFETIME,
        },
        _SIGNING_KEY,
        algorithm="HS256",
    )


def verify_stop_token(token: str) -> str:
    """
    Returns the address_id the token was made for.
    Raises StopTokenExpiredError or StopTokenInvalidError.
    """
    try:
        payload = jwt.decode(
            token,
            _SIGNING_KEY,
            algorithms=["HS256"],
            audience=STOP_AUDIENCE,
            options={"require": ["sub", "aud", "exp"]},
        )
    except jwt.ExpiredSignatureError as e:
        raise StopTokenExpiredError("Stop token has expired.") from e
    except jwt.InvalidTokenError as e:
        raise StopTokenInvalidError("Stop token is not valid.") from e
    return payload["sub"]


def stop_page_url(token: str) -> str:
    """The page on the site that asks for confirmation. Opening it changes nothing."""
    return f"{UNIVERSEATY_URL.rstrip('/')}/?{urlencode({'stop': token})}"


def unsubscribe_headers(token: str) -> dict[str, str]:
    """
    One-click unsubscribe headers (RFC 2369, RFC 8058).
    Empty if the public API address isn't known, since a broken link is worse than none.
    RFC 8058 requires https.
    """
    if not PUBLIC_API_URL.startswith("https://"):
        return {}
    url = f"{PUBLIC_API_URL.rstrip('/')}{STOP_ENDPOINT_PATH}?{urlencode({'token': token})}"
    return {
        "List-Unsubscribe": f"<{url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
