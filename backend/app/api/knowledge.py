"""Manager-only knowledge upload, indexing, and evidence routes."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from threading import BoundedSemaphore
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from app.api.documents import DocumentRoute, Manager, _form, _UPLOAD_SLOTS, _validate_headers, _upload_contract
from app.api.initiations import _bounded_request, _reverify_subject
from app.db.business_queries import Page, Pagination
from app.db.document_records import DocumentError, DocumentSummary
from app.db.knowledge_records import KnowledgeRecords, KnowledgeVersion
from app.document_processing import _verify_bytes, link_upload, upload_identity
from app.integrations.document_storage import StorageError, StorageFailure, open_document_storage
from app.knowledge import (
    MAX_QUERY_CHARACTERS, MAX_RESULTS, KnowledgeHit, KnowledgePassage, chunk_pdf, embed_chunks, embed_search,
    knowledge_embedder,
)
from app.pdf_parser import PdfParseError, parse_pdf

_INDEX_SLOTS = BoundedSemaphore(1)
_SEARCH_SLOTS = BoundedSemaphore(2)


class KnowledgeRoute(DocumentRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()
        bound_json = self.path.endswith(("/index", "/search"))

        async def route(request: Request) -> Response:
            try:
                return await handle(_bounded_request(request, 4096) if bound_json else request)
            except HTTPException:
                raise
            except Exception:
                return JSONResponse({"detail": {"code": "processing_failed"}}, status_code=500,
                                    headers={"Cache-Control": "no-store"})

        return route


router = APIRouter(prefix="/knowledge", tags=["knowledge"], route_class=KnowledgeRoute)


class KnowledgeUpload(BaseModel):
    document_id: UUID
    version: KnowledgeVersion


class KnowledgeDetail(Page[KnowledgeVersion]):
    document: DocumentSummary
    active_id: UUID | None


class IndexRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    observed_at: AwareDatetime
    expected_active_id: UUID | None
    recover: bool = Field(default=False, strict=True)


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=MAX_QUERY_CHARACTERS)]
    top_k: Annotated[int, Field(strict=True, ge=1, le=MAX_RESULTS)] = 4


def _records(request: Request, manager: Manager) -> KnowledgeRecords:
    return KnowledgeRecords(request.app.state.runtime_database, manager)


async def _fresh(request: Request, manager: Manager) -> None:
    if await request.is_disconnected():
        raise DocumentError(409, "execution_interrupted")
    await _reverify_subject(request, manager)
    if await request.is_disconnected():
        raise DocumentError(409, "execution_interrupted")


async def _upload(request: Request, response: Response, manager: Manager, document_id: UUID | None,
                  reconcile_only: bool) -> KnowledgeUpload:
    nonce = _validate_headers(request)
    if not _UPLOAD_SLOTS.acquire(blocking=False):
        raise DocumentError(503, "upload_busy")
    try:
        title, pdf = await _form(request, initial=document_id is None)
        records = _records(request, manager)
        await _fresh(request, manager)
        await run_in_threadpool(records.verify_schema)
        upload = await run_in_threadpool(upload_identity, manager, nonce, document_id, title, pdf, knowledge=True)
        version, created = await link_upload(
            records, request.app.state.settings, upload, pdf, reconcile_only=reconcile_only,
            reverify_bearer=lambda: _fresh(request, manager),
        )
        response.status_code = 201 if created else 200
        return KnowledgeUpload(document_id=upload.object.document_id, version=version)
    finally:
        _UPLOAD_SLOTS.release()


@router.get("")
def library(request: Request, manager: Manager, page: Annotated[Pagination, Query()]) -> Page[DocumentSummary]:
    items, more = _records(request, manager).library(page.limit, page.offset)
    return Page[DocumentSummary](items=items, has_more=more, **page.model_dump())


@router.post("", status_code=201, openapi_extra=_upload_contract(initial=True))
async def upload(request: Request, response: Response, manager: Manager, reconcile_only: bool = False) -> KnowledgeUpload:
    return await _upload(request, response, manager, None, reconcile_only)


@router.post("/search")
async def search(request: Request, manager: Manager, body: SearchRequest) -> list[KnowledgeHit]:
    if not _SEARCH_SLOTS.acquire(blocking=False):
        raise DocumentError(503, "knowledge_search_busy")
    try:
        settings = request.app.state.settings
        records = _records(request, manager)
        if not await run_in_threadpool(records.has_index):
            return []
        vector = await run_in_threadpool(lambda: embed_search(knowledge_embedder(settings), body.query))
        await _fresh(request, manager)
        return await run_in_threadpool(records.search, vector, body.top_k)
    finally:
        _SEARCH_SLOTS.release()


@router.get("/chunks/{chunk_id}")
def passage(request: Request, manager: Manager, chunk_id: UUID) -> KnowledgePassage:
    return _records(request, manager).passage(chunk_id)


@router.get("/{document_id}")
def detail(request: Request, manager: Manager, document_id: UUID,
           page: Annotated[Pagination, Query()]) -> KnowledgeDetail:
    document, items, active_id, more = _records(request, manager).knowledge_detail(document_id, page.limit, page.offset)
    return KnowledgeDetail(document=document, items=items, active_id=active_id, has_more=more, **page.model_dump())


@router.post("/{document_id}/versions", status_code=201, openapi_extra=_upload_contract(initial=False))
async def append(request: Request, response: Response, manager: Manager, document_id: UUID,
                 reconcile_only: bool = False) -> KnowledgeUpload:
    return await _upload(request, response, manager, document_id, reconcile_only)


@router.post("/{document_id}/versions/{version_id}/index")
async def index(request: Request, manager: Manager, document_id: UUID, version_id: UUID,
                body: IndexRequest) -> KnowledgeVersion:
    if not _INDEX_SLOTS.acquire(blocking=False):
        raise DocumentError(503, "knowledge_index_busy")
    try:
        records = _records(request, manager)
        await _fresh(request, manager)
        claim = await run_in_threadpool(records.claim_index, document_id, version_id, body.observed_at,
                                        body.expected_active_id, recover=body.recover)
        if isinstance(claim, KnowledgeVersion):
            return claim
        settings = request.app.state.settings
        error = None
        pages = None
        embedded = []
        try:
            async with open_document_storage(settings) as storage:
                pdf = await storage.download(claim.object)
            if pdf is None:
                raise DocumentError(503, "source_unavailable")
            await run_in_threadpool(_verify_bytes, claim, pdf)
            await _fresh(request, manager)

            parsed = await run_in_threadpool(parse_pdf, pdf)
            chunks = await run_in_threadpool(chunk_pdf, parsed)
            await _fresh(request, manager)
            vectors = await run_in_threadpool(lambda: embed_chunks(knowledge_embedder(settings), claim.title, chunks))
            pages, embedded = parsed.page_count, list(zip(chunks, vectors, strict=True))
        except StorageError as cause:
            error = "source_integrity_failed" if cause.code == StorageFailure.CONTENT_MISMATCH else "source_unavailable"
        except PdfParseError as cause:
            error = cause.code.value
        except DocumentError as cause:
            if cause.code == "execution_interrupted":
                raise
            error = cause.code
        await _fresh(request, manager)
        return await run_in_threadpool(records.finish_index, claim, pages, embedded, error)
    finally:
        _INDEX_SLOTS.release()
