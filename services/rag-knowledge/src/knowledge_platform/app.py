from contextlib import asynccontextmanager

import psycopg
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .audit import router as audit_router
from .analytics.routes import router as analytics_router
from .faq_mining.routes import router as faq_mining_router
from .auth import require_permission, router as auth_router
from .chat.routes import router as chat_router
from .chat.service import ChatService
from .config import Settings
from .db import Db, close_pools, database_status
from .model_settings import router as model_settings_router
from .organization import router as organization_router
from .knowledge.routes import router as knowledge_router
from .knowledge_gaps.routes import router as knowledge_gaps_router
from .knowledge.request_budget import KnowledgeRequestBudget
from .faq.routes import router as faq_router
from .managed_knowledge.routes import resolve_request_id, router as managed_knowledge_router
from .managed_knowledge.store import close_managed_store


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        try:
            yield
        finally:
            close_managed_store(app_instance)
            close_pools()

    app = FastAPI(title="知识库管理平台", version=__version__, lifespan=lifespan)
    app.state.settings = settings or Settings()
    app.state.chat_service = ChatService(app.state.settings)
    app.add_middleware(KnowledgeRequestBudget, settings=app.state.settings)

    @app.middleware("http")
    async def identify_request(request: Request, call_next):
        request.state.request_id = resolve_request_id(request.headers.get("X-Request-ID"))
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        codes = {401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict"}
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": codes.get(exc.status_code, "request_error"), "detail": exc.detail,
                     "request_id": request.state.request_id},
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # Avoid echoing submitted credentials from Pydantic's input field.
        return JSONResponse(status_code=422, content={
            "code": "validation_error", "detail": "请求参数不合法", "request_id": request.state.request_id,
        })

    @app.exception_handler(psycopg.OperationalError)
    async def database_error(request: Request, exc: psycopg.OperationalError):
        return JSONResponse(status_code=503, content={
            "code": "database_unavailable", "detail": "数据库暂不可用", "request_id": request.state.request_id,
        })

    app.include_router(auth_router, prefix="/api")
    app.include_router(audit_router, prefix="/api")
    app.include_router(analytics_router, prefix="/api")
    app.include_router(faq_mining_router, prefix="/api")
    app.include_router(organization_router, prefix="/api")
    app.include_router(model_settings_router, prefix="/api")
    app.include_router(knowledge_router, prefix="/api")
    app.include_router(chat_router, prefix="/api")
    app.include_router(faq_router, prefix="/api")
    app.include_router(knowledge_gaps_router, prefix="/api")
    app.include_router(managed_knowledge_router, prefix="/api")

    @app.get("/api/health", tags=["状态"])
    def health():
        return {"status": "ok", "version": __version__}

    @app.get("/api/health/ready", tags=["状态"], dependencies=[Depends(require_permission("settings:read"))])
    def readiness(db: Db):
        status = database_status(db)
        retrieval_ready = all(extension["installed_version"] for extension in status["extensions"].values())
        return {"status": "ok", "retrieval_ready": retrieval_ready, **status}

    return app
