"""Web Push delivery: RFC 8030 transport, RFC 8291 encryption and RFC 8292 VAPID.

Payload encryption is delegated to ``http_ece`` (the library pywebpush uses); the VAPID
token is an ES256 JWT signed with PyJWT. Both run on ``cryptography``, which the backend
already depends on, and the request itself goes out through the shared ``httpx`` client.

Push endpoints and receiver keys are capabilities: anyone holding them can notify that
browser. Nothing here logs them; callers should log only :func:`push_service_host`.
"""

from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

import http_ece
import httpx
import jwt
import sentry_sdk
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sentry_sdk.client import NonRecordingClient

# RFC 8292 §2 caps the token lifetime at 24 hours; half of that leaves room for clock skew.
VAPID_TOKEN_LIFETIME_SECONDS = 12 * 60 * 60
# Push services must accept at least 4096 bytes of ciphertext (RFC 8030 §7.2). aes128gcm adds
# an 86-byte header and a 17-byte record trailer, so this leaves comfortable headroom.
MAX_PAYLOAD_BYTES = 3072
_UNCOMPRESSED_P256_POINT_BYTES = 65
_UNCOMPRESSED_POINT_PREFIX = 0x04
_AUTH_SECRET_BYTES = 16
_PRIVATE_KEY_BYTES = 32

# The browser push services in use today. Subscriptions are browser-issued, but the athlete's
# client sends the endpoint to us, so an allowlist keeps the scheduler from POSTing to other
# hosts on someone's behalf. Exact hosts where the service has one; suffixes only where the
# service hands out per-region hosts.
_PUSH_SERVICE_HOSTS = frozenset(
    {
        "fcm.googleapis.com",  # Chrome, Edge on Android, Samsung Internet, Opera (FCM)
        "updates.push.services.mozilla.com",  # Firefox (autopush)
    }
)
_PUSH_SERVICE_HOST_SUFFIXES = (
    ".notify.windows.com",  # Edge on Windows (WNS), e.g. wns2-by3p.notify.windows.com
    ".push.apple.com",  # Safari and iOS Home Screen web apps, e.g. web.push.apple.com
)

PushOutcome = Literal["delivered", "expired", "failed"]


class _NoHttpxTracingClient(NonRecordingClient):
    """Active client with no integrations so Sentry's HttpxIntegration skips push POSTs.

    ``Scope.get_client()`` falls back to the global client whenever a scope's client reports
    ``is_active() == False``, so returning ``True`` here keeps the push capability URL out of
    Sentry HTTPX spans and trace-propagation headers while leaving sibling spans intact.
    """

    def is_active(self) -> bool:
        return True


_NO_HTTPX_TRACING_CLIENT = _NoHttpxTracingClient()


class WebPushConfigurationError(ValueError):
    """The VAPID key pair or subject is missing or malformed."""


def b64url_decode(value: str) -> bytes:
    """Decode unpadded or padded base64url; raises ``ValueError`` on bad input."""
    stripped = value.strip()
    try:
        return base64.urlsafe_b64decode(stripped + "=" * (-len(stripped) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Value is not valid base64url.") from exc


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


_ASCII_DELETE = 0x7F


def _parse_endpoint(endpoint: str) -> httpx.URL | None:
    """Parse with the same parser that sends the request, so validation and delivery agree.

    ``urlsplit`` silently drops tabs and newlines, so ``https://evil\t.googleapis.com`` used
    to validate as a Google host and then make httpx raise mid-run. Control characters and
    spaces are never part of a push service URL, so they are refused outright.
    """
    if any(ord(char) <= ord(" ") or ord(char) == _ASCII_DELETE for char in endpoint):
        return None
    try:
        return httpx.URL(endpoint)
    except httpx.InvalidURL:
        return None


def push_service_host(endpoint: str) -> str:
    """The endpoint's host only: safe to log, unlike the full capability URL."""
    url = _parse_endpoint(endpoint)
    return url.host.lower() if url is not None else ""


def is_allowed_push_endpoint(endpoint: str) -> bool:
    url = _parse_endpoint(endpoint)
    if url is None:
        return False
    host = url.host.lower()
    return (
        url.scheme == "https"
        and url.port is None
        and not url.userinfo
        and (
            host in _PUSH_SERVICE_HOSTS
            or any(host.endswith(suffix) for suffix in _PUSH_SERVICE_HOST_SUFFIXES)
        )
    )


def validate_receiver_keys(p256dh: str, auth: str) -> None:
    """Reject keys that cannot belong to a browser subscription before they are stored."""
    point = b64url_decode(p256dh)
    message = "p256dh must be an uncompressed P-256 public key."
    if len(point) != _UNCOMPRESSED_P256_POINT_BYTES or point[0] != _UNCOMPRESSED_POINT_PREFIX:
        raise ValueError(message)
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    except ValueError as exc:  # not a point on the curve
        raise ValueError(message) from exc
    if len(b64url_decode(auth)) != _AUTH_SECRET_BYTES:
        raise ValueError("auth must be a 16-byte secret.")


@dataclass(frozen=True)
class VapidKeys:
    private_key: ec.EllipticCurvePrivateKey
    public_key: str
    subject: str

    @classmethod
    def from_config(cls, *, public_key: str, private_key: str, subject: str) -> VapidKeys:
        """Load the raw base64url key pair that ``web-push generate-vapid-keys`` prints."""
        if not (public_key and private_key and subject):
            raise WebPushConfigurationError("Web Push VAPID keys and subject are not configured.")
        if not subject.startswith(("mailto:", "https://")):
            raise WebPushConfigurationError("The VAPID subject must be a mailto: or https: URL.")
        try:
            raw = b64url_decode(private_key)
        except ValueError as exc:
            raise WebPushConfigurationError("The VAPID private key is not base64url.") from exc
        if len(raw) != _PRIVATE_KEY_BYTES:
            raise WebPushConfigurationError("The VAPID private key must be 32 raw bytes.")
        try:
            key = ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())
        except ValueError as exc:  # zero, or not below the curve order
            raise WebPushConfigurationError("The VAPID private key is not a P-256 key.") from exc
        derived = b64url_encode(
            key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        )
        # Browsers subscribe with the public key and push services verify the signature with
        # it, so a mismatched pair would fail every send with 403. Refuse it up front.
        if derived != public_key.strip().rstrip("="):
            raise WebPushConfigurationError("The VAPID public key does not match the private key.")
        return cls(private_key=key, public_key=derived, subject=subject)


@dataclass(frozen=True)
class PushTarget:
    endpoint: str
    p256dh: str
    auth: str


@dataclass(frozen=True)
class PushMessage:
    """One encrypted push: the plaintext, how long the service may hold it, and its topic."""

    payload: bytes
    ttl_seconds: int
    topic: str


@dataclass(frozen=True)
class PushResult:
    outcome: PushOutcome
    status_code: int | None


def encrypt_payload(
    payload: bytes,
    *,
    p256dh: str,
    auth: str,
    salt: bytes | None = None,
    sender_private_key: ec.EllipticCurvePrivateKey | None = None,
) -> bytes:
    """RFC 8291 aes128gcm body. ``salt`` and ``sender_private_key`` exist for test vectors."""
    sender = sender_private_key or ec.generate_private_key(ec.SECP256R1())
    return http_ece.encrypt(
        payload,
        salt=salt or os.urandom(16),
        private_key=sender,
        dh=b64url_decode(p256dh),
        auth_secret=b64url_decode(auth),
        version="aes128gcm",
    )


def vapid_authorization(endpoint: str, keys: VapidKeys, *, now: float) -> str:
    """The ``Authorization: vapid`` header value for one push service origin."""
    parts = urlsplit(endpoint)
    claims = {
        "aud": f"{parts.scheme}://{parts.netloc}",
        "exp": int(now) + VAPID_TOKEN_LIFETIME_SECONDS,
        "sub": keys.subject,
    }
    token = jwt.encode(claims, keys.private_key, algorithm="ES256")
    return f"vapid t={token}, k={keys.public_key}"


async def send_web_push(
    client: httpx.AsyncClient,
    target: PushTarget,
    message: PushMessage,
    *,
    keys: VapidKeys,
    now: float,
) -> PushResult:
    """Send one message. 404/410 mean the subscription is gone; anything else non-2xx fails.

    The TTL bounds how stale a message can arrive: a phone that is off all morning drops it
    instead of showing a morning reminder in the evening. ``Topic`` (RFC 8030 §5.4) lets the
    push service replace an undelivered message with the same topic instead of queueing a
    second one, a second guard against duplicates.
    """
    if len(message.payload) > MAX_PAYLOAD_BYTES:
        raise ValueError("Web Push payload is too large.")
    if not is_allowed_push_endpoint(target.endpoint):
        return PushResult(outcome="failed", status_code=None)
    body = encrypt_payload(message.payload, p256dh=target.p256dh, auth=target.auth)
    headers = {
        "Authorization": vapid_authorization(target.endpoint, keys, now=now),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(max(message.ttl_seconds, 0)),
        "Topic": message.topic,
        "Urgency": "normal",
    }
    try:
        with sentry_sdk.new_scope() as scope:
            scope.set_client(_NO_HTTPX_TRACING_CLIENT)
            response = await client.post(target.endpoint, content=body, headers=headers)
    except (httpx.HTTPError, httpx.InvalidURL):
        # InvalidURL is not an HTTPError; neither may abort the other athletes' reminders.
        return PushResult(outcome="failed", status_code=None)
    status = response.status_code
    if httpx.codes.is_success(status):
        return PushResult(outcome="delivered", status_code=status)
    if status in (httpx.codes.NOT_FOUND, httpx.codes.GONE):
        return PushResult(outcome="expired", status_code=status)
    return PushResult(outcome="failed", status_code=status)
