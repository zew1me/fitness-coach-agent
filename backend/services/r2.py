from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import PurePosixPath
from uuid import uuid4

from aiobotocore.client import AioBaseClient
from aiobotocore.config import AioConfig
from aiobotocore.session import get_session
from fastapi import HTTPException

from backend.config import settings
from backend.models.storage import PresignUploadRequest, PresignUploadResponse

logger = logging.getLogger(__name__)


class R2Service:
    """Read and write user-scoped R2 objects with server-side credentials.

    Browsers never receive a storage-signed URL (issue #98): they ask for an upload
    intent, then send the bytes to the backend proxy (``POST /api/chat/attachments/upload``),
    which writes to R2. R2 bucket CORS therefore stays unconfigured.

    Storage I/O is natively async through ``aiobotocore`` (issue #554), so an upload or
    download no longer holds a worker thread for its whole duration.
    """

    def __init__(self, *, client: AioBaseClient | None = None) -> None:
        # An injected client (tests) is used as-is on any loop. A built client owns an
        # aiohttp connector bound to the loop that created it, so it is remembered with
        # that loop and rebuilt if a different loop ever asks for it.
        self._client = client
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._client_injected = client is not None
        self._client_exit_stack: AsyncExitStack | None = None

    async def aclose(self) -> None:
        """Close the client this service built; an injected client belongs to its caller."""
        stack, self._client_exit_stack = self._client_exit_stack, None
        if self._client_injected:
            return
        self._client = None
        self._client_loop = None
        if stack is not None:
            await stack.aclose()

    def create_upload_intent(
        self, *, user_id: str, request: PresignUploadRequest
    ) -> PresignUploadResponse:
        """Reserve a user-scoped object key for a proxied upload.

        No presigned storage URL is minted: ``upload_url`` stays empty and ``method`` is
        ``POST`` because the bytes go to the backend proxy, not to R2 directly.
        """
        self._ensure_configured()
        object_key = self._build_object_key(user_id=user_id, request=request)
        return PresignUploadResponse(
            object_key=object_key,
            public_url=self._build_public_url(object_key),
            headers={"Content-Type": request.content_type},
            method="POST",
        )

    async def upload_file(
        self, *, user_id: str, object_key: str, body: bytes, content_type: str
    ) -> PresignUploadResponse:
        """Upload a file directly to R2 and return upload metadata.

        Takes the bytes rather than a file object: every caller already holds a bounded
        payload (Vercel caps the proxied request at 4.5 MB, zip members are capped too),
        and bytes give the S3 checksum and retry logic a seekable body without sync reads
        on the event loop.
        """
        self._ensure_configured()
        self._validate_object_key_scope(user_id=user_id, object_key=object_key)

        client = await self._get_client()
        await client.put_object(
            Bucket=settings.r2_bucket,
            Key=object_key,
            Body=body,
            ContentType=content_type,
        )
        logger.info(
            "r2 upload complete user_id=%s key_ref=%s",
            user_id,
            self._object_key_log_ref(object_key),
        )

        return PresignUploadResponse(
            upload_url="",  # Not used for direct uploads
            object_key=object_key,
            public_url=self._build_public_url(object_key),
            headers={"Content-Type": content_type},
            method="POST",  # Indicate this was a direct upload
        )

    async def delete_file(self, *, user_id: str, object_key: str) -> None:
        """Delete a user-scoped object from R2."""
        self._ensure_configured()
        self._validate_object_key_scope(user_id=user_id, object_key=object_key)
        client = await self._get_client()
        await client.delete_object(Bucket=settings.r2_bucket, Key=object_key)
        logger.info(
            "r2 delete complete user_id=%s key_ref=%s",
            user_id,
            self._object_key_log_ref(object_key),
        )

    async def download_file_bytes(self, *, user_id: str, object_key: str) -> bytes:
        """Download a user-scoped object from R2."""
        self._ensure_configured()
        self._validate_object_key_scope(user_id=user_id, object_key=object_key)
        client = await self._get_client()
        key_ref = self._object_key_log_ref(object_key)
        logger.debug("r2 download start user_id=%s key_ref=%s", user_id, key_ref)
        response = await client.get_object(Bucket=settings.r2_bucket, Key=object_key)
        async with response["Body"] as stream:
            data = await stream.read()
        logger.debug("r2 download done user_id=%s key_ref=%s bytes=%d", user_id, key_ref, len(data))
        return data

    async def _get_client(self) -> AioBaseClient:
        """Return the memoized client, building it on first use in this event loop.

        The client lives for the whole process, closed only by ``aclose()`` from the app
        lifespan: on Vercel the process is frozen between requests and reclaimed
        wholesale, so keeping the connection pool is what lets a warm instance skip the
        TLS handshake (the same trade-off as the vision client in
        ``backend/services/screenshot.py``).
        """
        if self._client_injected and self._client is not None:
            return self._client
        loop = asyncio.get_running_loop()
        if self._client is None or self._client_loop is not loop:
            stack = AsyncExitStack()
            client = await self._build_client(stack)
            # Two first requests can race through the await above; keep the first client
            # this loop stored so every caller shares one connection pool, and close ours.
            if self._client is None or self._client_loop is not loop:
                self._release_displaced_client()
                self._client = client
                self._client_loop = loop
                self._client_exit_stack = stack
            else:
                await stack.aclose()
        return self._client

    def _release_displaced_client(self) -> None:
        """Close the client being replaced for a new loop, on the loop that owns it.

        aiohttp connectors must be closed on their own loop. If that loop is still open
        the close is scheduled there; a closed loop can no longer run it (and its
        transports went with it), so the stack is simply dropped.
        """
        stack, old_loop = self._client_exit_stack, self._client_loop
        self._client_exit_stack = None
        if stack is None or old_loop is None or old_loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(stack.aclose(), old_loop)
        except RuntimeError:
            # The loop closed between the check above and scheduling; nothing can run there.
            logger.debug("r2 displaced client loop closed before cleanup could be scheduled")

    async def _build_client(self, stack: AsyncExitStack) -> AioBaseClient:
        # ``create_client`` returns an async context manager. Entering it on ``stack``
        # keeps the client open until ``aclose()`` unwinds the stack at app shutdown.
        return await stack.enter_async_context(
            get_session().create_client(
                "s3",
                aws_access_key_id=settings.r2_access_key_id,
                aws_secret_access_key=settings.r2_secret_access_key,
                endpoint_url=self._resolve_endpoint_url(),
                config=AioConfig(signature_version="s3v4"),
                region_name="auto",
            )
        )

    def _build_object_key(self, *, user_id: str, request: PresignUploadRequest) -> str:
        return self.build_object_key(
            user_id=user_id, filename=request.filename, purpose=request.purpose
        )

    def build_object_key(self, *, user_id: str, filename: str, purpose: str) -> str:
        """Build a fresh user-scoped object key.

        Shared by the proxied upload-intent flow and direct server-side uploads (e.g. zip
        image members re-uploaded via ``upload_file``).
        """
        purpose_segment = self._sanitize_segment(purpose)
        extension = self._extract_extension(filename)
        date_prefix = datetime.now(UTC).strftime("%Y/%m/%d")
        object_name = f"{uuid4()}{extension}"
        return str(PurePosixPath("users", user_id, purpose_segment, date_prefix, object_name))

    def _build_public_url(self, object_key: str) -> str | None:
        base = self._configured_value(settings.r2_public_base_url)
        if base is None:
            return None
        return f"{base.rstrip('/')}/{object_key}"

    def resolve_object_key(self, *, object_key: str, public_url: str | None) -> str:
        """Return the authoritative object key for a referenced upload.

        The coach passes both an ``object_key`` and a ``public_url`` back into the
        upload-processing tool. The model reliably transcribes the distinctive
        ``public_url`` but corrupts the long opaque ``object_key`` (splicing the
        user-UUID head onto the file-UUID tail), which then fails the per-user
        scope check with a 403. When we can derive the key from ``public_url``
        deterministically, that value wins; otherwise we fall back to the
        model-supplied ``object_key``.
        """
        derived = self._object_key_from_public_url(public_url)
        return derived or object_key

    def _object_key_from_public_url(self, public_url: str | None) -> str | None:
        """Invert ``_build_public_url``: recover the object key from a public URL.

        Only URLs under the configured R2 base are trusted — that distinctive
        prefix is what makes the derivation safe. Anything else (base unset, an
        unrelated host, a model-hallucinated URL) returns ``None`` so the caller
        falls back to the supplied ``object_key``.
        """
        url = self._configured_value(public_url)
        base = self._configured_value(settings.r2_public_base_url)
        if url is None or base is None:
            return None
        prefix = f"{base.rstrip('/')}/"
        if not url.startswith(prefix):
            return None
        return url[len(prefix) :].lstrip("/") or None

    def _object_key_log_ref(self, object_key: str) -> str:
        return sha256(object_key.encode("utf-8")).hexdigest()[:12]

    def _ensure_configured(self) -> None:
        missing = [
            name
            for name, value in {
                "R2_ACCESS_KEY_ID": settings.r2_access_key_id,
                "R2_SECRET_ACCESS_KEY": settings.r2_secret_access_key,
                "R2_BUCKET": settings.r2_bucket,
            }.items()
            if self._configured_value(value) is None
        ]
        if missing:
            missing_names = ", ".join(sorted(missing))
            raise HTTPException(
                status_code=500,
                detail=f"R2 upload support is not configured. Missing: {missing_names}",
            )

    def _extract_extension(self, filename: str) -> str:
        suffix = PurePosixPath(filename.strip()).suffix.lower()
        if not suffix:
            return ""
        return suffix[:16]

    def _resolve_endpoint_url(self) -> str:
        endpoint_url = self._configured_value(settings.r2_endpoint_url)
        if endpoint_url is not None:
            return endpoint_url

        account_id = self._configured_value(settings.r2_account_id)
        if account_id is None:
            raise HTTPException(
                status_code=500,
                detail="R2 endpoint is not configured. Set R2_ENDPOINT_URL or R2_ACCOUNT_ID.",
            )
        return f"https://{account_id}.r2.cloudflarestorage.com"

    def _sanitize_segment(self, value: str) -> str:
        normalized = "".join(
            character if character.isalnum() or character in {"-", "_"} else "-"
            for character in value.strip().lower()
        ).strip("-")
        if not normalized:
            return "upload"
        return normalized[:64]

    def _validate_object_key_scope(self, *, user_id: str, object_key: str) -> None:
        """Validate that the object_key belongs to the authenticated user."""
        expected_prefix = f"users/{user_id}/"
        if not object_key.startswith(expected_prefix):
            raise HTTPException(
                status_code=403,
                detail="Access denied: object key does not belong to authenticated user",
            )

    def _configured_value(self, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        return stripped
