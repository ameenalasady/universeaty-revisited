# src/timetable_checker/web_push.py
"""
Web Push: reads the subscription a browser made for one device, and sends it one encrypted
message (RFC 8030, 8188, 8291 and 8292).

The address of a subscription, the endpoint, comes from the visitor and this server sends
requests to it. So only the push services of the browsers are allowed, and redirects
aren't followed. Whoever knows an endpoint can speak for that device, so endpoints and
keys are never logged or returned.
"""

import base64
import logging
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import Enum, auto
from urllib.parse import urlsplit

import jwt
import requests
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from urllib3.exceptions import NewConnectionError

from .config import UNIVERSEATY_URL

log = logging.getLogger(__name__)
# At the DEBUG level, which can be turned on while the backend runs, it logs the whole
# address of every request
logging.getLogger("urllib3.connectionpool").setLevel(logging.INFO)

# Chrome and most browsers based on it, Firefox, Safari, and Edge on Windows. The whole
# address has to match, so there is no room for a user name, a port or a trick that
# another parser reads differently.
_ENDPOINT = re.compile(
    r"https://(?:fcm\.googleapis\.com"
    r"|updates\.push\.services\.mozilla\.com"
    r"|(?:[a-z0-9-]+\.)+push\.apple\.com"
    r"|(?:[a-z0-9-]+\.)+notify\.windows\.com)"
    r"/[A-Za-z0-9._~:@!$&'()*+,;=%/?-]+"
)
MAX_ENDPOINT_LENGTH = 1024

TIMEOUT_SECONDS = (5, 10)  # connect, read
TTL_SECONDS = 60 * 60  # the seat is gone by then
VAPID_LIFETIME_SECONDS = 12 * 60 * 60  # the standard allows 24 hours

RECORD_SIZE = 4096
# What is left of a record after the header (86 bytes), the tag (16) and the delimiter (1)
MAX_PAYLOAD_LENGTH = RECORD_SIZE - 103


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _decode(text: object, length: int) -> bytes:
    """Raises ValueError unless it is base64url of this many bytes."""
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}=?=?", text):
        raise ValueError("not base64url")
    text = text.rstrip("=")
    data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if len(data) != length:
        raise ValueError("wrong length")
    return data


def _public_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def _read_public_key(data: bytes) -> ec.EllipticCurvePublicKey:
    """Raises ValueError unless it is a point on the curve."""
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), data)


# --- Our key ---


class VapidKey:
    """Shows the push services that all messages come from the same server."""

    def __init__(self, secret: str):
        """Raises ValueError if it isn't a P-256 private key in base64url."""
        self._private = ec.derive_private_key(
            int.from_bytes(_decode(secret, 32), "big"), ec.SECP256R1()
        )
        self.public = _encode(_public_bytes(self._private))

    def authorization(self, endpoint: str) -> str:
        url = urlsplit(endpoint)
        token = jwt.encode(
            {
                "aud": f"{url.scheme}://{url.netloc}",
                "exp": int(time.time()) + VAPID_LIFETIME_SECONDS,
                "sub": UNIVERSEATY_URL,
            },
            self._private,
            algorithm="ES256",
        )
        return f"vapid t={token}, k={self.public}"


def load_vapid_key(
    env: Mapping[str, str] = os.environ,
) -> tuple[VapidKey | None, str | None]:
    """Returns the key, or None if notifications are off, and what is wrong with it."""
    secret = env.get("VAPID_PRIVATE_KEY", "").strip()
    if not secret:
        return None, None  # not set up, which is fine
    try:
        return VapidKey(secret), None
    except ValueError:
        return None, "VAPID_PRIVATE_KEY is not a valid key"


# --- The devices ---


@dataclass(frozen=True)
class PushDevice:
    """A browser on one device, as its subscription describes it."""

    endpoint: str
    p256dh: str
    auth: str

    def __repr__(self) -> str:
        return "PushDevice(...)"  # keeps the endpoint out of logs and tracebacks

    @property
    def host(self) -> str:
        return urlsplit(self.endpoint).netloc


def is_allowed_endpoint(endpoint: object) -> bool:
    return (
        isinstance(endpoint, str)
        and len(endpoint) <= MAX_ENDPOINT_LENGTH
        and _ENDPOINT.fullmatch(endpoint) is not None
    )


def read_device(subscription: object) -> PushDevice | None:
    """Reads what PushSubscription.toJSON() returns. None if anything is wrong with it."""
    try:
        keys = subscription["keys"]
        public, auth = _decode(keys["p256dh"], 65), _decode(keys["auth"], 16)
        _read_public_key(public)
        endpoint = subscription["endpoint"]
    except (KeyError, TypeError, ValueError):
        return None
    if not is_allowed_endpoint(endpoint):
        return None
    return PushDevice(endpoint, _encode(public), _encode(auth))


# --- Encryption ---


def _derive(secret: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    return HKDF(SHA256(), length, salt, info).derive(secret)


def encrypt(
    payload: bytes,
    device: PushDevice,
    salt: bytes | None = None,
    sender: ec.EllipticCurvePrivateKey | None = None,
) -> bytes:
    """
    Encrypts a message so that only the device can read it (RFC 8291), as one record of
    "aes128gcm" (RFC 8188). The salt and the sender's key are new for every message. Only
    the tests set them.
    """
    if len(payload) > MAX_PAYLOAD_LENGTH:
        raise ValueError("The message is too long.")
    salt = salt or os.urandom(16)
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    sender_public = _public_bytes(sender)
    device_public = _decode(device.p256dh, 65)

    shared = sender.exchange(ec.ECDH(), _read_public_key(device_public))
    secret = _derive(
        shared,
        _decode(device.auth, 16),
        b"WebPush: info\0" + device_public + sender_public,
        32,
    )
    key = _derive(secret, salt, b"Content-Encoding: aes128gcm\0", 16)
    nonce = _derive(secret, salt, b"Content-Encoding: nonce\0", 12)
    return (
        salt
        + RECORD_SIZE.to_bytes(4, "big")
        + bytes([len(sender_public)])
        + sender_public
        # The 2 marks the end of the last record
        + AESGCM(key).encrypt(nonce, payload + b"\x02", None)
    )


# --- Sending ---


class Outcome(Enum):
    ACCEPTED = auto()
    GONE = auto()  # the subscription has ended
    TRY_AGAIN = auto()  # too many messages, or a problem at the push service
    UNREACHABLE = auto()  # no connection, so not sent
    NO_ANSWER = auto()  # may have been sent
    REFUSED = auto()


@dataclass(frozen=True)
class SendResult:
    outcome: Outcome
    status: int | None = None
    retry_after: float = 0


def _read_retry_after(value: str | None) -> float:
    """Seconds from now, or 0 if there is no usable value."""
    value = (value or "").strip()
    if value.isdecimal():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return 0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def _classify(status: int) -> Outcome:
    if 200 <= status < 300:
        return Outcome.ACCEPTED
    if status in (404, 410):
        return Outcome.GONE
    if status == 429 or status >= 500:
        return Outcome.TRY_AGAIN
    return Outcome.REFUSED  # also a redirect


def _was_not_sent(error: requests.RequestException) -> bool:
    if isinstance(error, (requests.ConnectTimeout, requests.exceptions.SSLError)):
        return True
    reason = getattr(error.args[0], "reason", None) if error.args else None
    return isinstance(reason, NewConnectionError)


def send(key: VapidKey, device: PushDevice, payload: bytes) -> SendResult:
    """Sends one message. Never raises for anything the push service or network does."""
    # The list of push services may have changed since the device was saved
    if not is_allowed_endpoint(device.endpoint):
        return SendResult(Outcome.GONE)
    body = encrypt(payload, device)
    headers = {
        "Authorization": key.authorization(device.endpoint),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(TTL_SECONDS),
        "Urgency": "high",
    }
    try:
        # The body of the answer isn't needed, so it isn't read (stream)
        with requests.post(
            device.endpoint,
            data=body,
            headers=headers,
            timeout=TIMEOUT_SECONDS,
            allow_redirects=False,
            stream=True,
        ) as response:
            return SendResult(
                _classify(response.status_code),
                response.status_code,
                _read_retry_after(response.headers.get("Retry-After")),
            )
    except requests.RequestException as e:
        # Only the type: the message contains the endpoint
        log.warning(f"Web push: no answer from {device.host} ({type(e).__name__}).")
        return SendResult(
            Outcome.UNREACHABLE if _was_not_sent(e) else Outcome.NO_ANSWER
        )
