"""Web Push encryption, VAPID and delivery classification (#665)."""

import os
from typing import Any

import http_ece
import httpx
import jwt
import pytest
import sentry_sdk
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from backend.services.web_push import (
    MAX_PAYLOAD_BYTES,
    PushMessage,
    PushTarget,
    VapidKeys,
    WebPushConfigurationError,
    b64url_decode,
    b64url_encode,
    encrypt_payload,
    is_allowed_push_endpoint,
    push_service_host,
    send_web_push,
    validate_receiver_keys,
    vapid_authorization,
)

ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc123:secret-token"
NOW = 1_800_000_000.0


def _raw_private(key: ec.EllipticCurvePrivateKey) -> str:
    return b64url_encode(key.private_numbers().private_value.to_bytes(32, "big"))


def _public(key: ec.EllipticCurvePrivateKey) -> str:
    return b64url_encode(
        key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    )


def _vapid_keys() -> VapidKeys:
    key = ec.generate_private_key(ec.SECP256R1())
    return VapidKeys.from_config(
        public_key=_public(key), private_key=_raw_private(key), subject="mailto:coach@example.test"
    )


def _receiver() -> tuple[ec.EllipticCurvePrivateKey, PushTarget]:
    key = ec.generate_private_key(ec.SECP256R1())
    return key, PushTarget(ENDPOINT, _public(key), b64url_encode(os.urandom(16)))


def test_encryption_matches_the_rfc_8291_appendix_a_vector() -> None:
    sender = ec.derive_private_key(
        int.from_bytes(b64url_decode("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"),
        ec.SECP256R1(),
    )
    body = encrypt_payload(
        b"When I grow up, I want to be a watermelon",
        p256dh="BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
        auth="BTBZMqHH6r4Tts7J_aSIgg",
        salt=b64url_decode("DGv6ra1nlYgDCS1FRnbzlw"),
        sender_private_key=sender,
    )
    assert b64url_encode(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYW"
        "AmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgS"
        "xsj_Qulcy4a-fN"
    )


def test_vapid_keys_reject_missing_mismatched_or_malformed_config() -> None:
    key, other = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    subject = "mailto:coach@example.test"
    with pytest.raises(WebPushConfigurationError, match="not configured"):
        VapidKeys.from_config(public_key="", private_key="", subject="")
    with pytest.raises(WebPushConfigurationError, match="does not match"):
        VapidKeys.from_config(
            public_key=_public(other), private_key=_raw_private(key), subject=subject
        )
    with pytest.raises(WebPushConfigurationError, match="subject"):
        VapidKeys.from_config(
            public_key=_public(key), private_key=_raw_private(key), subject="coach@example.test"
        )
    with pytest.raises(WebPushConfigurationError, match="32 raw bytes"):
        VapidKeys.from_config(public_key=_public(key), private_key="AAAA", subject=subject)
    # 32 bytes of zero decode fine but are not a valid scalar; this must not crash startup.
    with pytest.raises(WebPushConfigurationError, match="not a P-256 key"):
        VapidKeys.from_config(public_key=_public(key), private_key="A" * 43, subject=subject)


def test_vapid_token_is_scoped_to_the_push_service_origin() -> None:
    keys = _vapid_keys()
    header = vapid_authorization(ENDPOINT, keys, now=NOW)
    assert header.startswith("vapid t=")
    token, public = header.removeprefix("vapid t=").split(", k=")
    assert public == keys.public_key
    claims = jwt.decode(
        token,
        keys.private_key.public_key(),
        algorithms=["ES256"],
        audience="https://fcm.googleapis.com",
        options={"verify_exp": False},
    )
    assert claims["sub"] == "mailto:coach@example.test"
    assert claims["exp"] == int(NOW) + 12 * 60 * 60
    # The capability path never appears in the token.
    assert "secret-token" not in token


@pytest.mark.parametrize(
    ("endpoint", "allowed"),
    [
        (ENDPOINT, True),
        ("https://updates.push.services.mozilla.com/wpush/v2/x", True),
        ("https://web.push.apple.com/QH0", True),
        ("https://wns2-by3p.notify.windows.com/w/?token=x", True),
        ("http://fcm.googleapis.com/fcm/send/x", False),
        ("https://fcm.googleapis.com:8443/fcm/send/x", False),
        ("https://evil.example.test/googleapis.com", False),
        ("https://googleapis.com.evil.test/x", False),
        ("https://169.254.169.254/latest", False),
        ("https://storage.googleapis.com/bucket/object", False),
        ("https://www.mozilla.com/x", False),
        ("https://evil.example.test\t.googleapis.com/fcm/send/x", False),
        ("https://evil.example.test\n.googleapis.com/fcm/send/x", False),
        ("https://fcm.googleapis.com/fcm/send/a b", False),
        ("https://user:pass@fcm.googleapis.com/fcm/send/x", False),
        ("https://[::1/fcm", False),
    ],
)
def test_only_known_push_services_are_allowed(endpoint: str, allowed: bool) -> None:
    assert is_allowed_push_endpoint(endpoint) is allowed


def test_push_service_host_drops_the_capability_path() -> None:
    assert push_service_host(ENDPOINT) == "fcm.googleapis.com"


def test_receiver_keys_must_be_a_p256_point_and_a_16_byte_secret() -> None:
    _, target = _receiver()
    validate_receiver_keys(target.p256dh, target.auth)
    with pytest.raises(ValueError, match="P-256"):
        validate_receiver_keys(b64url_encode(b"\x04" + b"\x00" * 64), target.auth)
    with pytest.raises(ValueError, match="16-byte"):
        validate_receiver_keys(target.p256dh, b64url_encode(b"short"))


async def test_send_encrypts_for_the_receiver_and_sets_rfc_8030_headers() -> None:
    receiver_key, target = _receiver()
    keys = _vapid_keys()
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(201)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await send_web_push(
            client,
            target,
            PushMessage(payload=b'{"title":"Today"}', ttl_seconds=3600, topic="workout-reminder"),
            keys=keys,
            now=NOW,
        )

    assert result.outcome == "delivered"
    assert result.status_code == 201
    request = captured[0]
    assert str(request.url) == ENDPOINT
    assert request.headers["TTL"] == "3600"
    assert request.headers["Topic"] == "workout-reminder"
    assert request.headers["Content-Encoding"] == "aes128gcm"
    assert request.headers["Urgency"] == "normal"
    assert request.headers["Authorization"].startswith("vapid t=")
    plaintext = http_ece.decrypt(
        request.content,
        private_key=receiver_key,
        auth_secret=b64url_decode(target.auth),
        version="aes128gcm",
    )
    assert plaintext == b'{"title":"Today"}'


@pytest.mark.parametrize(
    ("status", "outcome"),
    [(201, "delivered"), (202, "delivered"), (404, "expired"), (410, "expired"),
     (400, "failed"), (403, "failed"), (413, "failed"), (429, "failed"), (503, "failed")],
)  # fmt: skip
async def test_status_codes_map_to_outcomes(status: int, outcome: str) -> None:
    _, target = _receiver()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(status))
    ) as client:
        result = await send_web_push(
            client,
            target,
            PushMessage(payload=b"{}", ttl_seconds=60, topic="t"),
            keys=_vapid_keys(),
            now=NOW,
        )
    assert result.outcome == outcome
    assert result.status_code == status


async def test_transport_errors_fail_without_raising() -> None:
    _, target = _receiver()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await send_web_push(
            client,
            target,
            PushMessage(payload=b"{}", ttl_seconds=60, topic="t"),
            keys=_vapid_keys(),
            now=NOW,
        )
    assert result.outcome == "failed"
    assert result.status_code is None


async def test_unknown_push_service_is_never_contacted() -> None:
    _, target = _receiver()
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(201)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await send_web_push(
            client,
            PushTarget("https://internal.example.test/hook", target.p256dh, target.auth),
            PushMessage(payload=b"{}", ttl_seconds=60, topic="t"),
            keys=_vapid_keys(),
            now=NOW,
        )
    assert result.outcome == "failed"
    assert calls == []


async def test_endpoint_that_validated_but_cannot_be_requested_fails_quietly() -> None:
    """Delivery never raises for a bad stored endpoint, even one saved before stricter checks."""
    _, target = _receiver()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(201))
    ) as client:
        result = await send_web_push(
            client,
            PushTarget("https://evil.test\t.googleapis.com/x", target.p256dh, target.auth),
            PushMessage(payload=b"{}", ttl_seconds=60, topic="t"),
            keys=_vapid_keys(),
            now=NOW,
        )
    assert result.outcome == "failed"


async def test_oversized_payload_is_refused() -> None:
    _, target = _receiver()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(201))
    ) as client:
        with pytest.raises(ValueError, match="too large"):
            await send_web_push(
                client,
                target,
                PushMessage(payload=b"x" * (MAX_PAYLOAD_BYTES + 1), ttl_seconds=60, topic="t"),
                keys=_vapid_keys(),
                now=NOW,
            )


async def test_push_endpoint_is_excluded_from_sentry_httpx_spans() -> None:
    """Push endpoints are capability URLs and must never appear in Sentry trace spans."""
    _, target = _receiver()
    secret_endpoint = "https://fcm.googleapis.com/fcm/send/secret-capability-token?k=1"
    secret_target = PushTarget(secret_endpoint, target.p256dh, target.auth)
    captured_transactions: list[object] = []
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(201)

    class _NoopTransport(sentry_sdk.transport.Transport):
        def capture_envelope(self, envelope: Any) -> None:
            del envelope

    def capture_transaction(event: Any, _hint: Any) -> Any:
        captured_transactions.append(event)
        return event

    global_scope = sentry_sdk.get_global_scope()
    original_client = global_scope.client
    sentry_sdk.init(
        dsn="https://public@example.ingest.sentry.io/1",
        traces_sample_rate=1.0,
        before_send_transaction=capture_transaction,
        transport=_NoopTransport(),
    )
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with sentry_sdk.start_transaction(name="workout-reminders-run"):
                await client.get("https://example.test/health")
                result = await send_web_push(
                    client,
                    secret_target,
                    PushMessage(payload=b"{}", ttl_seconds=60, topic="t"),
                    keys=_vapid_keys(),
                    now=NOW,
                )
                await client.get("https://example.test/after")
    finally:
        sentry_sdk.get_client().close()
        global_scope.set_client(original_client)

    assert not sentry_sdk.get_client().is_active()
    assert result.outcome == "delivered"
    assert len(captured_transactions) == 1
    serialized = str(captured_transactions[0])
    assert "secret-capability-token" not in serialized
    assert "fcm.googleapis.com" not in serialized
    assert "https://example.test/health" in serialized
    assert "https://example.test/after" in serialized
    push_request = seen_requests[1]
    assert "sentry-trace" not in push_request.headers
    assert "baggage" not in push_request.headers
