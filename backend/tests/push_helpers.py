"""Shared pieces of the notification tests: browsers, and a push service on localhost."""

import base64
import json
import os
import secrets
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import jwt
import urllib3.util.connection
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from timetable_checker.web_push import VapidKey, read_device

FCM, MOZILLA = "fcm.googleapis.com", "updates.push.services.mozilla.com"
APPLE, WINDOWS = "web.push.apple.com", "wns2-par02p.notify.windows.com"


def encode(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def point(key):
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def new_vapid_secret():
    return encode(secrets.token_bytes(32))


class Browser:
    """One browser with a subscription, which can read the messages sent to it."""

    def __init__(self, host=FCM, key=None, auth=None):
        self.key = key or ec.generate_private_key(ec.SECP256R1())
        self.auth = auth or os.urandom(16)
        self.path = f"/send/{secrets.token_urlsafe(20)}"
        self.endpoint = f"https://{host}{self.path}"

    @property
    def subscription(self):
        """What PushSubscription.toJSON() returns."""
        return {
            "endpoint": self.endpoint,
            "expirationTime": None,
            "keys": {"p256dh": encode(point(self.key)), "auth": encode(self.auth)},
        }

    @property
    def device(self):
        return read_device(self.subscription)

    def decrypt(self, body):
        """Written from the RFCs for the receiving side, without the code under test."""
        salt, size, length = body[:16], int.from_bytes(body[16:20], "big"), body[20]
        sender, record = body[21 : 21 + length], body[21 + length :]
        assert length == 65 and len(record) <= size
        public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender)

        def hkdf(secret, salt, info, length):
            return HKDF(SHA256(), length, salt, info).derive(secret)

        secret = hkdf(
            self.key.exchange(ec.ECDH(), public),
            self.auth,
            b"WebPush: info\0" + point(self.key) + sender,
            32,
        )
        key = hkdf(secret, salt, b"Content-Encoding: aes128gcm\0", 16)
        nonce = hkdf(secret, salt, b"Content-Encoding: nonce\0", 12)
        padded = AESGCM(key).decrypt(nonce, record, None).rstrip(b"\0")
        assert padded[-1:] == b"\x02"
        return padded[:-1]


class PushService(ThreadingHTTPServer):
    """
    Answers for all push services. Each answer is a status, or "hang", "drop" (the answer
    is lost) or "closed" (no connection at all).
    """

    daemon_threads = True

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            server = self.server
            body = self.rfile.read(int(self.headers["Content-Length"]))
            with server.lock:
                server.received.append((self.path, dict(self.headers), body))
                answer = server.next_answer(self.path)
            if answer == "hang":
                server.released.wait(20)
            if answer in ("hang", "drop"):
                self.close_connection = True
                return
            self.send_response(answer)
            for name, value in server.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST

    def __init__(self, authority):
        super().__init__(("127.0.0.1", 0), self.Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        authority.issue_cert(FCM, MOZILLA, APPLE, WINDOWS).configure_cert(context)
        self.socket = context.wrap_socket(self.socket, server_side=True)
        self.lock = threading.Lock()
        self.released = threading.Event()
        self.received = []
        self.connections = []
        self.answer = 201
        self.answers = {}  # by path, if it isn't the same for all
        self.headers = {}
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    def handle_error(self, request, client_address):
        pass

    def next_answer(self, path):
        answer = self.answers.get(path, self.answer)
        if isinstance(answer, list):
            return answer.pop(0) if len(answer) > 1 else answer[0]
        return answer

    def connect(self, address, *args, **kwargs):
        """Takes the place of urllib3's function, so that nothing leaves this machine."""
        if address[0] == "127.0.0.1":  # the tests' other servers
            return real_connect(address, *args, **kwargs)
        self.connections.append(address)
        if self.answer == "closed":
            raise ConnectionRefusedError("refused")
        return real_connect(self.server_address, *args, **kwargs)

    def messages(self, browser):
        """What was sent to a browser, decrypted."""
        return [
            json.loads(browser.decrypt(body))
            for path, _, body in self.received
            if path == browser.path
        ]

    def close(self):
        self.released.set()
        self.shutdown()
        self.server_close()


real_connect = urllib3.util.connection.create_connection


def running_push_service(authority, tmp_path, monkeypatch):
    """A generator for a fixture."""
    ca_file = tmp_path / "push-ca.pem"
    authority.cert_pem.write_to_path(ca_file)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(ca_file))
    service = PushService(authority)
    with patch.object(urllib3.util.connection, "create_connection", service.connect):
        yield service
    service.close()


def check_authorization(header, key: VapidKey, host):
    """That a push service would accept it. Returns the claims."""
    scheme, _, rest = header.partition(" ")
    assert scheme == "vapid"
    fields = dict(part.split("=", 1) for part in rest.split(", "))
    assert fields["k"] == key.public
    public = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), decode(fields["k"])
    )
    claims = jwt.decode(
        fields["t"], public, algorithms=["ES256"], audience=f"https://{host}"
    )
    assert time.time() < claims["exp"] <= time.time() + 24 * 60 * 60
    return claims
