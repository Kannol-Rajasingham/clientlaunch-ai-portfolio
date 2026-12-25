from collections.abc import Awaitable, Callable
from hashlib import sha256
from uuid import UUID, uuid4, uuid5

from starlette.concurrency import run_in_threadpool

from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.document_records import DocumentError, DocumentRecords, UploadIdentity, UploadResult, VersionSummary
from app.integrations.document_storage import ObjectIdentity, StorageError, StorageFailure, open_document_storage
from app.pdf_parser import PdfErrorCode, PdfParseError, parse_pdf

_UPLOAD_NAMESPACE = UUID("0de47840-5d8d-40cf-b608-a926da6d1c75")
_PARSER_UNAVAILABLE = {PdfErrorCode.PARSER_BUSY, PdfErrorCode.PARSER_TIMEOUT, PdfErrorCode.WORKER_FAILED}


def upload_identity(manager: ManagerContext, nonce: UUID, document_id: UUID | None,
                    title: str | None, pdf: bytes, *, knowledge: bool = False) -> UploadIdentity:
    scope = f"{manager.organization_id}:{manager.profile_id}:{nonce}"
    if knowledge:
        scope = f"knowledge:{scope}"
    operation = "append" if document_id is not None else "initial"
    document = document_id if document_id is not None else uuid5(_UPLOAD_NAMESPACE, f"document:{scope}")
    version = uuid5(_UPLOAD_NAMESPACE, f"version:{operation}:{scope}:{document}")
    return UploadIdentity(ObjectIdentity(manager.organization_id, document, version), title, sha256(pdf).hexdigest(),
                          len(pdf))


def _verify_bytes(upload: UploadIdentity, original: bytes) -> None:
    if (len(original), sha256(original).hexdigest()) != (upload.byte_size, upload.sha256):
        raise StorageError(StorageFailure.CONTENT_MISMATCH)


async def _confirm_object(settings: Settings, upload: UploadIdentity, pdf: bytes, *, may_create: bool,
                          reverify_bearer: Callable[[], Awaitable[None]]) -> None:
    try:
        async with open_document_storage(settings) as storage:
            original = await storage.download(upload.object)
            if original is None and may_create:
                await reverify_bearer()
                try:
                    await storage.upload(upload.object, pdf)
                    return
                except StorageError as error:
                    if error.code not in (StorageFailure.UNCONFIRMED, StorageFailure.EXISTS):
                        raise
                # Reconcile one ambiguous or competing insert. Never reissue the write in this request.
                try:
                    original = await storage.download(upload.object)
                except StorageError as error:
                    if error.code == StorageFailure.CONTENT_MISMATCH:
                        raise
                    raise StorageError(StorageFailure.UNCONFIRMED) from None
            if original is None:
                raise StorageError(StorageFailure.UNCONFIRMED)
            await run_in_threadpool(_verify_bytes, upload, original)
    except StorageError as error:
        status = 409 if error.code == StorageFailure.CONTENT_MISMATCH else 503
        raise DocumentError(status, error.code.value) from None


def _parse(pdf: bytes) -> tuple[int | None, PdfErrorCode | None]:
    try:
        return parse_pdf(pdf).page_count, None
    except PdfParseError as error:
        return None, error.code


async def link_upload(records: DocumentRecords, settings: Settings, upload: UploadIdentity, pdf: bytes,
                      *, reconcile_only: bool,
                      reverify_bearer: Callable[[], Awaitable[None]]) -> tuple[VersionSummary, bool]:
    await reverify_bearer()
    version = await run_in_threadpool(records.lookup, upload)
    created = False
    if version is None:
        await _confirm_object(settings, upload, pdf, may_create=not reconcile_only, reverify_bearer=reverify_bearer)
        await reverify_bearer()
        try:
            version, created = await run_in_threadpool(records.link, upload)
        except DocumentError as error:
            if error.code == "database_unavailable":
                # The object is present. A permit holder can reconcile it using the same upload key and bytes.
                raise DocumentError(503, "document_link_unconfirmed") from None
            raise
    return version, created


async def process_upload(records: DocumentRecords, settings: Settings, upload: UploadIdentity, pdf: bytes,
                         *, reconcile_only: bool,
                         reverify_bearer: Callable[[], Awaitable[None]]) -> tuple[UploadResult, int]:
    document_id = upload.object.document_id
    version, created = await link_upload(
        records, settings, upload, pdf, reconcile_only=reconcile_only, reverify_bearer=reverify_bearer,
    )
    if version.status not in ("parsed", "failed"):
        token = uuid4()
        try:
            version, claimed = await run_in_threadpool(records.claim, upload.object, token)
            if claimed:
                if not created:
                    await _confirm_object(settings, upload, pdf, may_create=False, reverify_bearer=reverify_bearer)
                pages, error = await run_in_threadpool(_parse, pdf)
                await reverify_bearer()
                if error == PdfErrorCode.PARSER_BUSY:
                    await run_in_threadpool(records.release_claim, upload.object, token)
                    raise DocumentError(503, error.value)
                version = await run_in_threadpool(records.finalize, upload.object, token, pages, error)
        except DocumentError as error:
            if error.code == "database_unavailable":
                raise DocumentError(503, "processing_unconfirmed") from None
            raise

    return UploadResult(document_id=document_id, version=version), _status(version, created)


def _status(version: VersionSummary, created: bool) -> int:
    if version.status == "parsed":
        return 201 if created else 200
    if version.status == "failed":
        return 503 if version.error_code in _PARSER_UNAVAILABLE else 422
    return 202
