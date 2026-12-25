import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from threading import BoundedSemaphore
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel
from python_multipart.multipart import parse_options_header
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from app.api.authentication import require_authenticated_identity
from app.api.authorization import require_manager_context
from app.api.request_keys import idempotency_key
from app.db.authorization import ManagerContext
from app.db.business_queries import Pagination
from app.db.document_records import DocumentError, DocumentRecords, DocumentSummary, UploadResult, VersionSummary
from app.db.session import RuntimeDatabase
from app.document_processing import process_upload, upload_identity
from app.pdf_parser import MAX_INPUT_BYTES

MAX_MULTIPART_BYTES = MAX_INPUT_BYTES + 16 * 1024
UPLOAD_BODY_TIMEOUT = 20
_NO_STORE = {"Cache-Control": "no-store"}
_UPLOAD_SLOTS = BoundedSemaphore(2)
Manager = Annotated[ManagerContext, Depends(require_manager_context)]


class DocumentRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def no_store(request: Request) -> Response:
            try:
                response = await handle(request)
            except DocumentError as error:
                headers = {**_NO_STORE, "Retry-After": "1"} if error.code == "parser_busy" else _NO_STORE
                return JSONResponse({"detail": {"code": error.code}}, status_code=error.status, headers=headers)
            except RequestValidationError:
                return JSONResponse({"detail": {"code": "invalid_request"}}, status_code=422, headers=_NO_STORE)
            except HTTPException as error:
                error.headers = {**(error.headers or {}), **_NO_STORE}
                raise
            response.headers.update(_NO_STORE)
            return response

        return no_store


class CompleteMultipartParser(MultiPartParser):
    finished = False
    part_bytes = 0

    def on_part_begin(self) -> None:
        self.part_bytes = 0
        super().on_part_begin()

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        self.part_bytes += end - start
        if self.part_bytes > MAX_INPUT_BYTES:
            raise DocumentError(413, "upload_too_large")
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        self.finished = True


class DocumentPage(BaseModel):
    items: list[DocumentSummary]
    limit: int
    offset: int


class DocumentDetail(BaseModel):
    document: DocumentSummary
    versions: list[VersionSummary]
    limit: int
    offset: int


class ProblemDetail(BaseModel):
    code: str


class DocumentProblem(BaseModel):
    detail: ProblemDetail | str


_UPLOAD_RESPONSES = {
    200: {"model": UploadResult, "description": "Existing parsed version"},
    202: {"model": UploadResult, "description": "Version is being processed"},
    400: {"model": DocumentProblem, "description": "Invalid multipart data or upload key"},
    401: {"model": DocumentProblem, "description": "Authentication required"},
    403: {"model": DocumentProblem, "description": "Application access denied"},
    404: {"model": DocumentProblem, "description": "Document not found"},
    408: {"model": DocumentProblem, "description": "Upload body timed out"},
    409: {"model": DocumentProblem, "description": "Upload identity or processing conflict"},
    413: {"model": DocumentProblem, "description": "Upload too large"},
    415: {"model": DocumentProblem, "description": "Multipart form required"},
    422: {"model": UploadResult | DocumentProblem, "description": "PDF rejected or request invalid"},
    503: {
        "model": UploadResult | DocumentProblem,
        "description": "Unavailable or unconfirmed operation",
        "headers": {"Retry-After": {"description": "Seconds to wait before retrying after parser contention",
                                    "schema": {"type": "integer"}}},
    },
}


router = APIRouter(prefix="/documents", tags=["documents"], route_class=DocumentRoute)


def _records(request: Request, manager: ManagerContext) -> DocumentRecords:
    database = request.app.state.runtime_database
    if not isinstance(database, RuntimeDatabase):
        raise DocumentError(503, "database_unavailable")
    return DocumentRecords(database, manager)


async def _bounded_body(request: Request, finished: Callable[[], bool]) -> AsyncIterator[bytes]:
    seen = 0
    async for chunk in request.stream():
        seen += len(chunk)
        if seen > MAX_MULTIPART_BYTES:
            raise DocumentError(413, "upload_too_large")
        for start in range(0, len(chunk), 64 * 1024):
            yield chunk[start:start + 64 * 1024]
    if not finished():
        # Raise while the parser still owns every temporary file, including unfinished parts.
        raise MultiPartException("Incomplete multipart data.")


def _validate_headers(request: Request) -> UUID:
    lengths = request.headers.getlist("content-length")
    if lengths:
        value = lengths[0]
        if len(lengths) != 1 or not value.isascii() or not value.isdecimal():
            raise DocumentError(400, "invalid_upload")
        if len(value) > 8 or int(value) > MAX_MULTIPART_BYTES:
            raise DocumentError(413, "upload_too_large")
    types = request.headers.getlist("content-type")
    if len(types) != 1 or len(types[0]) > 1024:
        raise DocumentError(415, "multipart_required")
    media, params = parse_options_header(types[0])
    if media.lower() != b"multipart/form-data":
        raise DocumentError(415, "multipart_required")
    if not re.fullmatch(rb"[0-9A-Za-z'()+_,./:=?-]{1,70}", params.get(b"boundary", b"")):
        raise DocumentError(400, "invalid_upload")
    key = idempotency_key(request.headers)
    if key is None:
        raise DocumentError(400, "upload_key_required")
    return key


async def _form(request: Request, *, initial: bool) -> tuple[str | None, bytes]:
    parser = CompleteMultipartParser(request.headers, _bounded_body(request, lambda: parser.finished), max_files=1,
                                     max_fields=int(initial), max_part_size=512)
    try:
        async with asyncio.timeout(UPLOAD_BODY_TIMEOUT):
            form = await parser.parse()
    except (MultiPartException, ClientDisconnect, ValueError):
        raise DocumentError(400, "invalid_upload") from None
    except TimeoutError:
        raise DocumentError(408, "upload_body_timeout") from None
    try:
        if sorted(key for key, _ in form.multi_items()) != (
            ["file", "title"] if initial else ["file"]
        ):
            raise DocumentError(400, "invalid_upload")
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise DocumentError(400, "invalid_upload")
        if file.size is None or file.size > MAX_INPUT_BYTES:
            raise DocumentError(413, "upload_too_large")
        title = form.get("title")
        if initial:
            title = title.strip() if isinstance(title, str) else ""
            if not title or len(title) > 120 or not title.isprintable():
                raise DocumentError(400, "invalid_document_title")
        pdf = await file.read(MAX_INPUT_BYTES + 1)
        if len(pdf) > MAX_INPUT_BYTES:
            raise DocumentError(413, "upload_too_large")
        if not pdf.startswith(b"%PDF-"):
            raise DocumentError(422, "not_pdf")
        return title, pdf
    finally:
        # Close every handle even if the request task was cancelled.
        await asyncio.shield(form.close())


def _upload_contract(*, initial: bool) -> dict:
    properties = {"file": {"type": "string", "format": "binary"}}
    if initial:
        properties["title"] = {"type": "string", "maxLength": 120}
    return {
        "parameters": [{"in": "header", "name": "Idempotency-Key", "required": True,
                        "schema": {"type": "string", "format": "uuid"},
                        "description": "One UUIDv4. Reuse it when retrying the same upload."}],
        "requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
            "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False,
        }}}},
    }


async def _upload(request: Request, response: Response, manager: ManagerContext, document_id: UUID | None,
                  reconcile_only: bool) -> UploadResult:
    async def reverify_bearer() -> None:
        # Read the same request header and bypass FastAPI's dependency result for a fresh verification.
        identity = await require_authenticated_identity(request)
        if identity.auth_user_id != manager.auth_user_id:
            raise HTTPException(401, "Invalid or missing bearer credentials.", headers={"WWW-Authenticate": "Bearer"})

    nonce = _validate_headers(request)
    if not _UPLOAD_SLOTS.acquire(blocking=False):
        raise DocumentError(503, "upload_busy")
    try:
        title, pdf = await _form(request, initial=document_id is None)
        upload = await run_in_threadpool(upload_identity, manager, nonce, document_id, title, pdf)
        result, response.status_code = await process_upload(
            _records(request, manager), request.app.state.settings, upload, pdf, reconcile_only=reconcile_only,
            reverify_bearer=reverify_bearer,
        )
        return result
    finally:
        _UPLOAD_SLOTS.release()


@router.post("", status_code=201, responses=_UPLOAD_RESPONSES, openapi_extra=_upload_contract(initial=True))
async def create_document(request: Request, response: Response, manager: Manager,
                          reconcile_only: bool = False) -> UploadResult:
    return await _upload(request, response, manager, None, reconcile_only)


@router.post("/{document_id}/versions", status_code=201, responses=_UPLOAD_RESPONSES,
             openapi_extra=_upload_contract(initial=False))
async def append_version(request: Request, response: Response, manager: Manager,
                         document_id: UUID, reconcile_only: bool = False) -> UploadResult:
    return await _upload(request, response, manager, document_id, reconcile_only)


@router.get("")
def list_documents(request: Request, manager: Manager, page: Annotated[Pagination, Query()]) -> DocumentPage:
    records = _records(request, manager).list_documents(page.limit, page.offset)
    return DocumentPage(items=records, limit=page.limit, offset=page.offset)


@router.get("/{document_id}")
def document_detail(request: Request, manager: Manager, document_id: UUID,
                    page: Annotated[Pagination, Query()]) -> DocumentDetail:
    document, versions = _records(request, manager).detail(document_id, page.limit, page.offset)
    return DocumentDetail(document=document, versions=versions, limit=page.limit, offset=page.offset)
