import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from threading import Lock

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.auth import router as auth_router
from app.api.business import router as business_router
from app.api.communication import router as communication_router
from app.api.documents import router as document_router
from app.api.health import router as health_router
from app.api.initiations import router as initiation_router
from app.api.knowledge import router as knowledge_router
from app.api.staffing import router as staffing_router
from app.core.config import Settings
from app.db.session import RuntimeDatabase


class ApiCorsMiddleware:
    def __init__(self, app: ASGIApp, origins: tuple[str, ...]) -> None:
        self._reads = CORSMiddleware(app, allow_origins=origins, allow_methods=["GET"],
                                     allow_headers=["Authorization"])
        self._uploads = CORSMiddleware(app, allow_origins=origins, allow_methods=["GET", "POST"],
                                       allow_headers=["Authorization", "Idempotency-Key"])
        self._advances = CORSMiddleware(app, allow_origins=origins, allow_methods=["GET", "POST"],
                                        allow_headers=["Authorization"])

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        keyed = path in {"/api/v1/documents", "/api/v1/initiations", "/api/v1/knowledge"} or re.fullmatch(
            r"/api/v1/(?:(?:documents|knowledge)/[a-fA-F0-9-]{36}/versions|"
            r"initiations/[a-fA-F0-9-]{36}/(?:revisions|review|clarifications/[a-fA-F0-9-]{36}/reply))", path,
        )
        advance = path == "/api/v1/knowledge/search" or re.fullmatch(
            r"/api/v1/(?:initiations/[a-fA-F0-9-]{36}/(?:start|retry|planning|staffing|proposals|decision)|"
            r"initiations/[a-fA-F0-9-]{36}/(?:clarifications/questions|communication/drafts"
            r"(?:/[a-fA-F0-9-]{36}/(?:decision|send|reconcile))?)|projects/[a-fA-F0-9-]{36}/onboarding-report|"
            r"knowledge/[a-fA-F0-9-]{36}/versions/[a-fA-F0-9-]{36}/index)", path,
        )
        middleware = self._uploads if keyed else self._advances if advance else self._reads
        await middleware(scope, receive, send)


def create_app(settings: Settings) -> FastAPI:
    runtime_database = RuntimeDatabase(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await run_in_threadpool(runtime_database.dispose)

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.state.settings = settings
    app.state.runtime_database = runtime_database
    app.state.contract_runner = Lock()
    app.add_middleware(ApiCorsMiddleware, origins=settings.cors_allowed_origins)
    app.include_router(health_router, prefix="/api/v1")
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(business_router, prefix="/api/v1")
    app.include_router(document_router, prefix="/api/v1")
    app.include_router(initiation_router, prefix="/api/v1")
    app.include_router(knowledge_router, prefix="/api/v1")
    app.include_router(staffing_router, prefix="/api/v1")
    app.include_router(communication_router, prefix="/api/v1")
    return app


app = create_app(Settings())
