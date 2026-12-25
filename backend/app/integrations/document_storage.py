import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

import httpx

from app.core.config import Settings
from app.integrations.supabase import SupabaseConfigurationError, supabase_api_key, supabase_project_origin
from app.pdf_parser import MAX_INPUT_BYTES

BUCKET = "clientlaunch-documents"
REQUEST_TIMEOUT = 8
MAX_ERROR_BYTES = 4096


@dataclass(frozen=True, slots=True)
class ObjectIdentity:
    organization_id: UUID
    document_id: UUID
    version_id: UUID

    @property
    def key(self) -> str:
        return f"{self.organization_id}/{self.document_id}/{self.version_id}.pdf"


class StorageFailure(StrEnum):
    UNAVAILABLE = "storage_unavailable"
    REJECTED = "storage_rejected"
    UNCONFIRMED = "storage_unconfirmed"
    EXISTS = "storage_object_exists"
    CONTENT_MISMATCH = "storage_content_mismatch"


class StorageError(Exception):
    def __init__(self, code: StorageFailure) -> None:
        self.code = code
        super().__init__(code.value)


async def _read_bounded(response: httpx.Response, limit: int, error: StorageFailure) -> bytes:
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise StorageError(error)
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > limit:
            raise StorageError(error)
        data.extend(chunk)
    return bytes(data)


async def _legacy_error(response: httpx.Response) -> tuple[str, str]:
    try:
        payload = json.loads(await _read_bounded(response, MAX_ERROR_BYTES, StorageFailure.UNAVAILABLE))
        if isinstance(payload, dict):
            return str(payload.get("statusCode")), str(payload.get("message", "")).strip().lower()
    except (ValueError, StorageError, RecursionError):
        pass
    return "", ""


class DocumentStorage:
    """Create-only access to one private bucket. No signing or management operations."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def upload(self, identity: ObjectIdentity, pdf: bytes) -> None:
        if not 0 < len(pdf) <= MAX_INPUT_BYTES:
            raise StorageError(StorageFailure.REJECTED)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with self._client.stream(
                    "POST", f"object/{BUCKET}/{identity.key}",
                    files={"file": ("document.pdf", pdf, "application/pdf")},
                    headers={"x-upsert": "false"},
                ) as response:
                    status = response.status_code
                    if status in (200, 201):
                        return
                    if status == 409 or (status == 400 and (
                        await _legacy_error(response)
                    )[1] in {"the resource already exists", "asset already exists"}):
                        raise StorageError(StorageFailure.EXISTS)
                    if 400 <= status < 500 and status not in {408, 429}:
                        raise StorageError(StorageFailure.REJECTED)
        except (httpx.HTTPError, TimeoutError):
            raise StorageError(StorageFailure.UNCONFIRMED) from None
        raise StorageError(StorageFailure.UNCONFIRMED)

    async def download(self, identity: ObjectIdentity) -> bytes | None:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with self._client.stream("GET", f"object/authenticated/{BUCKET}/{identity.key}") as response:
                    if response.status_code == 200:
                        return await _read_bounded(response, MAX_INPUT_BYTES, StorageFailure.CONTENT_MISMATCH)
                    if response.status_code == 404:
                        return None
                    if response.status_code == 400 and await _legacy_error(response) == ("404", "object not found"):
                        return None
        except (httpx.HTTPError, TimeoutError):
            raise StorageError(StorageFailure.UNAVAILABLE) from None
        raise StorageError(StorageFailure.UNAVAILABLE)


@asynccontextmanager
async def open_document_storage(settings: Settings) -> AsyncIterator[DocumentStorage]:
    try:
        origin = supabase_project_origin(settings)
        key = supabase_api_key(settings, admin=True)
    except SupabaseConfigurationError:
        raise StorageError(StorageFailure.UNAVAILABLE) from None
    async with httpx.AsyncClient(
        base_url=f"{origin}/storage/v1/",
        headers={"apikey": key, "Accept-Encoding": "identity", "Cache-Control": "no-cache"},
        timeout=REQUEST_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        yield DocumentStorage(client)
