import asyncio
import logging
import threading
from contextlib import AsyncExitStack
from typing import cast

import pytest
from aiobotocore.client import AioBaseClient
from fastapi import HTTPException

from backend.models.storage import PresignUploadRequest
from backend.services.r2 import R2Service


def test_build_object_key_scopes_to_user_and_purpose() -> None:
    service = R2Service()
    request = PresignUploadRequest(
        filename="Whoop Screenshot.PNG",
        content_type="image/png",
        content_length=1024,
        purpose="check in image",
    )

    object_key = service._build_object_key(user_id="user-123", request=request)

    assert object_key.startswith("users/user-123/check-in-image/")
    assert object_key.endswith(".png")


def test_build_object_key_public_method_scopes_to_user_and_purpose() -> None:
    # build_object_key is called directly by the zip-image re-upload path (there is
    # no PresignUploadRequest for that flow), so it needs its own coverage beyond
    # the _build_object_key wrapper above.
    service = R2Service()

    object_key = service.build_object_key(
        user_id="user-123", filename="shot.PNG", purpose="chat-attachment"
    )

    assert object_key.startswith("users/user-123/chat-attachment/")
    assert object_key.endswith(".png")


def test_build_object_key_public_method_sanitizes_purpose_and_generates_unique_names() -> None:
    service = R2Service()

    first = service.build_object_key(
        user_id="user-123", filename="run.gpx", purpose="Zip Activity Member!"
    )
    second = service.build_object_key(
        user_id="user-123", filename="run.gpx", purpose="Zip Activity Member!"
    )

    assert "/zip-activity-member/" in first
    assert first != second


def test_build_object_key_public_method_matches_wrapper_shape() -> None:
    # _build_object_key is now a thin wrapper around build_object_key; both must
    # produce keys with the same scoping/extension shape for the same inputs.
    service = R2Service()
    request = PresignUploadRequest(
        filename="race.fit",
        content_type="application/vnd.garmin.fit",
        content_length=2048,
        purpose="chat-attachment",
    )

    via_wrapper = service._build_object_key(user_id="user-123", request=request)
    via_public_method = service.build_object_key(
        user_id="user-123", filename="race.fit", purpose="chat-attachment"
    )

    assert via_wrapper.rsplit("/", 1)[0] == via_public_method.rsplit("/", 1)[0]
    assert via_wrapper.endswith(".fit")
    assert via_public_method.endswith(".fit")


def test_public_url_uses_configured_base(monkeypatch) -> None:
    service = R2Service()
    monkeypatch.setattr(
        "backend.services.r2.settings.r2_public_base_url",
        "https://cdn.example.com/training",
    )

    public_url = service._build_public_url("users/u/check-in-image/file.png")

    assert public_url == "https://cdn.example.com/training/users/u/check-in-image/file.png"


def test_resolve_object_key_prefers_public_url_over_mangled_key(monkeypatch) -> None:
    # The model reliably transcribes the distinctive public_url but corrupts the
    # long opaque object_key (splices the user-UUID head onto the file-UUID tail),
    # which then fails the per-user scope check with a 403. The public_url wins.
    service = R2Service()
    monkeypatch.setattr(
        "backend.services.r2.settings.r2_public_base_url",
        "https://pub-abc.r2.dev",
    )
    correct_key = (
        "users/c3b8909b-ea1b-4b55-86cd-6679c232edad/chat-attachment/2026/07/08/f7fad21d.fit"
    )
    mangled_key = "users/c3b8909b-ea1b-4bc8-ba17-7706c5e34e44.fit"

    resolved = service.resolve_object_key(
        object_key=mangled_key,
        public_url=f"https://pub-abc.r2.dev/{correct_key}",
    )

    assert resolved == correct_key


def test_resolve_object_key_handles_base_with_path(monkeypatch) -> None:
    service = R2Service()
    monkeypatch.setattr(
        "backend.services.r2.settings.r2_public_base_url",
        "https://cdn.example.com/training",
    )
    key = "users/u/chat-attachment/2026/07/08/file.fit"

    resolved = service.resolve_object_key(
        object_key="mangled",
        public_url=f"https://cdn.example.com/training/{key}",
    )

    assert resolved == key


def test_resolve_object_key_falls_back_when_public_url_absent(monkeypatch) -> None:
    service = R2Service()
    monkeypatch.setattr(
        "backend.services.r2.settings.r2_public_base_url",
        "https://pub-abc.r2.dev",
    )
    key = "users/u/chat-attachment/2026/07/08/file.fit"

    assert service.resolve_object_key(object_key=key, public_url=None) == key
    assert service.resolve_object_key(object_key=key, public_url="  ") == key


def test_resolve_object_key_falls_back_for_url_outside_configured_base(monkeypatch) -> None:
    # A public_url that isn't under the trusted R2 base is not authoritative;
    # keep the model-supplied object_key rather than deriving from a stray host.
    service = R2Service()
    monkeypatch.setattr(
        "backend.services.r2.settings.r2_public_base_url",
        "https://pub-abc.r2.dev",
    )
    key = "users/u/chat-attachment/2026/07/08/file.fit"

    resolved = service.resolve_object_key(
        object_key=key,
        public_url="https://evil.example.com/users/other/file.fit",
    )

    assert resolved == key


def test_object_key_log_ref_does_not_expose_storage_path() -> None:
    service = R2Service()
    object_key = "users/user-123/check-in-image/2026/04/26/private-race-file.gpx"

    log_ref = service._object_key_log_ref(object_key)

    assert len(log_ref) == 12
    assert log_ref != object_key
    assert "users/user-123" not in log_ref
    assert "private-race-file" not in log_ref


def test_blank_endpoint_url_without_account_id_is_missing_config(monkeypatch) -> None:
    service = R2Service()
    monkeypatch.setattr("backend.services.r2.settings.r2_endpoint_url", "")
    monkeypatch.setattr("backend.services.r2.settings.r2_account_id", None)

    with pytest.raises(HTTPException) as exc_info:
        service._resolve_endpoint_url()

    assert exc_info.value.status_code == 500
    assert (
        exc_info.value.detail
        == "R2 endpoint is not configured. Set R2_ENDPOINT_URL or R2_ACCOUNT_ID."
    )


def test_blank_endpoint_url_falls_back_to_account_id(monkeypatch) -> None:
    service = R2Service()
    monkeypatch.setattr("backend.services.r2.settings.r2_endpoint_url", "")
    monkeypatch.setattr("backend.services.r2.settings.r2_account_id", "account-123")

    endpoint_url = service._resolve_endpoint_url()

    assert endpoint_url == "https://account-123.r2.cloudflarestorage.com"


def _configure_r2(monkeypatch) -> None:
    monkeypatch.setattr("backend.services.r2.settings.r2_access_key_id", "access-key")
    monkeypatch.setattr("backend.services.r2.settings.r2_secret_access_key", "secret-key")
    monkeypatch.setattr("backend.services.r2.settings.r2_bucket", "bucket")


@pytest.mark.asyncio
async def test_get_client_reuses_built_client(monkeypatch) -> None:
    service = R2Service()
    built_clients = []

    async def build_client(_stack):
        client = object()
        built_clients.append(client)
        return client

    monkeypatch.setattr(service, "_build_client", build_client)

    first_client, second_client = await asyncio.gather(service._get_client(), service._get_client())
    third_client = await service._get_client()

    # Concurrent first requests may both build, but every caller ends up on one client.
    assert first_client is second_client is third_client
    assert third_client in built_clients


def test_get_client_rebuilds_for_a_new_event_loop(monkeypatch) -> None:
    # A built client owns an aiohttp connector bound to its loop; reusing it from
    # another loop fails, so a new loop must get its own client.
    service = R2Service()
    built_clients = []

    async def build_client(_stack):
        client = object()
        built_clients.append(client)
        return client

    monkeypatch.setattr(service, "_build_client", build_client)

    first_client = asyncio.run(service._get_client())
    second_client = asyncio.run(service._get_client())

    assert first_client is not second_client
    assert built_clients == [first_client, second_client]


def test_displaced_client_is_closed_on_its_own_loop_while_that_loop_runs(monkeypatch) -> None:
    # Review on #633: replacing a client for a new loop must not orphan the old pool.
    service = R2Service()
    closed_on: list[asyncio.AbstractEventLoop] = []
    cleanup_done = threading.Event()

    async def build_client(stack):
        async def record_close() -> None:
            closed_on.append(asyncio.get_running_loop())
            cleanup_done.set()

        stack.push_async_callback(record_close)
        return object()

    monkeypatch.setattr(service, "_build_client", build_client)
    owner_loop = asyncio.new_event_loop()
    owner_thread = threading.Thread(target=owner_loop.run_forever, daemon=True)
    owner_thread.start()
    try:
        first_client = asyncio.run_coroutine_threadsafe(service._get_client(), owner_loop).result(
            timeout=5
        )
        second_client = asyncio.run(service._get_client())

        assert second_client is not first_client
        assert cleanup_done.wait(timeout=5)
        assert closed_on == [owner_loop]
    finally:
        owner_loop.call_soon_threadsafe(owner_loop.stop)
        owner_thread.join(timeout=5)
        owner_loop.close()


def test_displaced_client_on_a_closed_loop_is_dropped_without_error(monkeypatch) -> None:
    # A closed loop can no longer run the cleanup; replacement must still succeed.
    service = R2Service()
    closes: list[str] = []

    async def build_client(stack):
        async def record_close() -> None:
            closes.append("closed")

        stack.push_async_callback(record_close)
        return object()

    monkeypatch.setattr(service, "_build_client", build_client)

    asyncio.run(service._get_client())  # asyncio.run closes this loop on return
    asyncio.run(service._get_client())

    assert closes == []


@pytest.mark.asyncio
async def test_build_client_returns_open_async_s3_client_for_r2(monkeypatch) -> None:
    _configure_r2(monkeypatch)
    monkeypatch.setattr("backend.services.r2.settings.r2_endpoint_url", "")
    monkeypatch.setattr("backend.services.r2.settings.r2_account_id", "account-123")
    service = R2Service()

    stack = AsyncExitStack()
    client = await service._build_client(stack)
    try:
        assert isinstance(client, AioBaseClient)
        assert client.meta.endpoint_url == "https://account-123.r2.cloudflarestorage.com"
        assert client.meta.region_name == "auto"
        assert client.meta.config.signature_version == "s3v4"
    finally:
        await stack.aclose()


@pytest.mark.asyncio
async def test_upload_file_awaits_put_object_with_bytes(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class Client:
        async def put_object(self, **kwargs):
            calls.append(kwargs)
            return {}

    _configure_r2(monkeypatch)
    monkeypatch.setattr("backend.services.r2.settings.r2_public_base_url", "")
    service = R2Service(client=cast(AioBaseClient, Client()))
    object_key = "users/user-123/chat-attachment/2026/04/26/shot.png"

    result = await service.upload_file(
        user_id="user-123", object_key=object_key, body=b"png-bytes", content_type="image/png"
    )

    assert calls == [
        {"Bucket": "bucket", "Key": object_key, "Body": b"png-bytes", "ContentType": "image/png"}
    ]
    assert result.object_key == object_key


@pytest.mark.asyncio
async def test_upload_file_rejects_other_users_key_before_calling_r2(monkeypatch) -> None:
    class ForbiddenClient:
        def __getattr__(self, name: str):
            raise AssertionError(f"out-of-scope upload must not reach R2 ({name})")

    _configure_r2(monkeypatch)
    service = R2Service(client=cast(AioBaseClient, ForbiddenClient()))

    with pytest.raises(HTTPException) as exc_info:
        await service.upload_file(
            user_id="user-123",
            object_key="users/someone-else/chat-attachment/x.png",
            body=b"x",
            content_type="image/png",
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_delete_file_awaits_delete_object(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class Client:
        async def delete_object(self, **kwargs):
            calls.append(kwargs)
            return {}

    _configure_r2(monkeypatch)
    service = R2Service(client=cast(AioBaseClient, Client()))
    object_key = "users/user-123/chat-attachment/2026/04/26/shot.png"

    await service.delete_file(user_id="user-123", object_key=object_key)

    assert calls == [{"Bucket": "bucket", "Key": object_key}]


@pytest.mark.asyncio
async def test_download_file_logs_key_ref_not_storage_path(monkeypatch, caplog) -> None:
    class Body:
        closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info) -> None:
            Body.closed = True

        async def read(self) -> bytes:
            return b"activity"

    class Client:
        async def get_object(self, **kwargs):
            return {"Body": Body()}

    service = R2Service(client=cast(AioBaseClient, Client()))
    object_key = "users/user-123/check-in-image/2026/04/26/private-race-file.gpx"
    monkeypatch.setattr("backend.services.r2.settings.r2_access_key_id", "access-key")
    monkeypatch.setattr("backend.services.r2.settings.r2_secret_access_key", "secret-key")
    monkeypatch.setattr("backend.services.r2.settings.r2_bucket", "bucket")
    caplog.set_level(logging.DEBUG, logger="backend.services.r2")

    data = await service.download_file_bytes(user_id="user-123", object_key=object_key)

    assert data == b"activity"
    assert Body.closed  # the streamed body is released back to the connection pool
    assert object_key not in caplog.text
    assert "private-race-file" not in caplog.text
    assert f"key_ref={service._object_key_log_ref(object_key)}" in caplog.text


def test_create_upload_intent_issues_no_storage_signed_url(monkeypatch) -> None:
    # Issue #98: browsers upload through the backend proxy, so the intent must not
    # touch the S3 client at all — any client call (e.g. generate_presigned_url)
    # would mean a browser-usable R2 URL is being minted again.
    class ForbiddenClient:
        def __getattr__(self, name: str):
            raise AssertionError(f"upload intent must not call the R2 client ({name})")

    service = R2Service(client=cast(AioBaseClient, ForbiddenClient()))
    monkeypatch.setattr("backend.services.r2.settings.r2_access_key_id", "access-key")
    monkeypatch.setattr("backend.services.r2.settings.r2_secret_access_key", "secret-key")
    monkeypatch.setattr("backend.services.r2.settings.r2_bucket", "bucket")
    monkeypatch.setattr(
        "backend.services.r2.settings.r2_public_base_url", "https://cdn.example.com"
    )
    request = PresignUploadRequest(
        filename="morning-run.gpx",
        content_type="application/gpx+xml",
        content_length=2048,
        purpose="chat-attachment",
    )

    intent = service.create_upload_intent(user_id="user-123", request=request)

    assert intent.upload_url == ""
    assert intent.method == "POST"
    assert intent.object_key.startswith("users/user-123/chat-attachment/")
    assert intent.object_key.endswith(".gpx")
    assert intent.public_url == f"https://cdn.example.com/{intent.object_key}"
    assert intent.headers == {"Content-Type": "application/gpx+xml"}


def test_create_upload_intent_requires_configuration(monkeypatch) -> None:
    service = R2Service()
    monkeypatch.setattr("backend.services.r2.settings.r2_access_key_id", None)
    request = PresignUploadRequest(
        filename="run.fit",
        content_type="application/vnd.garmin.fit",
        content_length=10,
        purpose="chat-attachment",
    )

    with pytest.raises(HTTPException) as exc_info:
        service.create_upload_intent(user_id="user-123", request=request)

    assert exc_info.value.status_code == 500


@pytest.mark.asyncio
async def test_aclose_closes_the_built_client_and_next_use_rebuilds(monkeypatch) -> None:
    _configure_r2(monkeypatch)
    monkeypatch.setattr("backend.services.r2.settings.r2_endpoint_url", "https://r2.example.com")
    service = R2Service()

    first_client = await service._get_client()
    await service.aclose()
    second_client = await service._get_client()
    try:
        assert second_client is not first_client
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_aclose_leaves_an_injected_client_to_its_owner() -> None:
    class Client:
        async def close(self) -> None:
            raise AssertionError("the service must not close a client it did not build")

    client = cast(AioBaseClient, Client())
    service = R2Service(client=client)

    await service.aclose()

    assert await service._get_client() is client


@pytest.mark.asyncio
async def test_concurrent_first_use_closes_the_losing_client(monkeypatch) -> None:
    service = R2Service()
    closed: list[str] = []
    builds = 0

    async def build_client(stack):
        nonlocal builds
        builds += 1
        name = f"client-{builds}"

        async def record_close() -> None:
            closed.append(name)

        stack.push_async_callback(record_close)
        await asyncio.sleep(0)  # let the other first request start building too
        return name

    monkeypatch.setattr(service, "_build_client", build_client)

    clients = await asyncio.gather(service._get_client(), service._get_client())

    assert clients[0] == clients[1]
    assert builds == 2
    assert closed == ["client-2"]
    await service.aclose()
    assert closed == ["client-2", "client-1"]
