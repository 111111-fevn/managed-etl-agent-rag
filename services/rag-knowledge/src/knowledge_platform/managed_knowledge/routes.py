"""HTTP routes for service-to-service managed ETL knowledge upsert and hard-isolated retrieval."""
from __future__ import annotations

from contextlib import asynccontextmanager
import hmac
import logging
import re
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ..config import Settings
from ..db import close_pools
from ..knowledge.request_budget import KnowledgeRequestBudget
from .contract import (
    MAX_REF_ID_CHARS,
    ManagedKnowledgeRejection,
    PruneParentRequest,
    QueryManagedKnowledgeRequest,
    ScopeKey,
    ScopeKind,
    SourceKind,
    UpsertBatchRequest,
)
from .store import close_managed_store, get_managed_store

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/managed-knowledge", tags=["项目级知识索引"])
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def resolve_request_id(header_value: str | None) -> str:
    if header_value:
        cleaned = header_value.strip()
        if _SAFE_REQUEST_ID_RE.match(cleaned):
            return cleaned
    return str(uuid4())


def create_managed_app(settings: Settings) -> FastAPI:
    """Lightweight FastAPI factory exposing /api/managed-knowledge/* without legacy chat imports."""

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        try:
            yield
        finally:
            close_managed_store(app_instance)
            close_pools()

    app = FastAPI(title="Managed RAG Knowledge Service", lifespan=lifespan)
    app.state.settings = settings
    app.add_middleware(KnowledgeRequestBudget, settings=settings)

    @app.middleware("http")
    async def identify_request(request: Request, call_next):
        request.state.request_id = resolve_request_id(request.headers.get("X-Request-ID"))
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "code": "validation_error",
                "detail": "请求参数不合法",
                "request_id": getattr(request.state, "request_id", ""),
            },
        )

    app.include_router(router, prefix="/api")
    return app


def _require_managed_token(
    request: Request,
    token: Annotated[str | None, Header(alias="X-Managed-Token")] = None,
) -> None:
    configured = request.app.state.settings.managed_knowledge_token
    if configured is None or not configured.get_secret_value().strip():
        raise HTTPException(503, "受管知识同步令牌未配置")
    expected = configured.get_secret_value()
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(401, "无效的受管知识服务令牌")


@router.get("/health", dependencies=[Depends(_require_managed_token)])
def managed_health(request: Request):
    store = get_managed_store(request.app)
    return store.health()


@router.post("/upsert", dependencies=[Depends(_require_managed_token)])
def upsert_managed_knowledge(body: UpsertBatchRequest, request: Request):
    store = get_managed_store(request.app)
    try:
        result = store.upsert_batch(body.items, prune_parent_refs=body.prune_parent_refs)
        logger.info(
            "managed_knowledge.upsert request_id=%s total=%d inserted=%d updated=%d skipped=%d pruned=%d",
            getattr(request.state, "request_id", ""),
            result["total"],
            result["inserted"],
            result["updated"],
            result["skipped"],
            result["pruned"],
        )
        return result
    except ManagedKnowledgeRejection as exc:
        logger.warning(
            "managed_knowledge.upsert_rejected request_id=%s code=%s",
            getattr(request.state, "request_id", ""),
            exc.code,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": exc.code,
                "detail": exc.detail,
                "request_id": getattr(request.state, "request_id", ""),
            },
        )


@router.post("/prune", dependencies=[Depends(_require_managed_token)])
def prune_managed_knowledge_parent(body: PruneParentRequest, request: Request):
    store = get_managed_store(request.app)
    scope_key = ScopeKey.from_fields(body.scope, body.tenant_id, body.project_id)
    pruned = store.prune_parent(
        scope_key=scope_key,
        parent_ref_id=body.parent_ref_id,
        active_ref_ids=body.active_ref_ids,
    )
    logger.info(
        "managed_knowledge.prune request_id=%s scope=%s parent_ref_id=%s pruned=%d",
        getattr(request.state, "request_id", ""),
        body.scope,
        body.parent_ref_id,
        pruned,
    )
    return {"pruned": pruned, "parent_ref_id": body.parent_ref_id, "scope": body.scope}


@router.post("/query", dependencies=[Depends(_require_managed_token)])
def query_managed_knowledge(body: QueryManagedKnowledgeRequest, request: Request):
    store = get_managed_store(request.app)
    return store.query(body)


@router.get("/items", dependencies=[Depends(_require_managed_token)])
def list_managed_knowledge(
    request: Request,
    tenant_id: str = Query(min_length=1, max_length=64),
    project_id: str = Query(min_length=1, max_length=64),
    include_global: bool = Query(default=True),
    source_kind: SourceKind | None = Query(default=None),
):
    store = get_managed_store(request.app)
    items = store.list_items(
        tenant_id=tenant_id,
        project_id=project_id,
        include_global=include_global,
        source_kind=source_kind,
    )
    return {"items": items, "total": len(items)}


def _delete_managed_item(
    request: Request,
    *,
    ref_id: str,
    scope: ScopeKind,
    tenant_id: str | None,
    project_id: str | None,
) -> dict[str, object]:
    if scope == "project_scoped" and (not tenant_id or not project_id):
        raise HTTPException(422, "删除 project_scoped 知识项必须提供 tenant_id 与 project_id")
    if scope == "global_readonly" and (tenant_id is not None or project_id is not None):
        raise HTTPException(422, "删除 global_readonly 知识项不得携带 tenant_id 或 project_id")
    store = get_managed_store(request.app)
    scope_key = ScopeKey.from_fields(scope, tenant_id, project_id)
    deleted = store.delete_item(scope_key=scope_key, ref_id=ref_id)
    if not deleted:
        raise HTTPException(404, "知识片段不存在")
    logger.info(
        "managed_knowledge.delete request_id=%s scope=%s ref_id=%s",
        getattr(request.state, "request_id", ""),
        scope,
        ref_id,
    )
    return {"deleted": True, "ref_id": ref_id, "scope": scope}


@router.delete("/items", dependencies=[Depends(_require_managed_token)])
def delete_managed_knowledge_query(
    request: Request,
    ref_id: str = Query(min_length=1, max_length=MAX_REF_ID_CHARS),
    scope: ScopeKind = Query(...),
    tenant_id: str | None = Query(default=None, min_length=1, max_length=64),
    project_id: str | None = Query(default=None, min_length=1, max_length=64),
):
    return _delete_managed_item(
        request,
        ref_id=ref_id,
        scope=scope,
        tenant_id=tenant_id,
        project_id=project_id,
    )


@router.post("/backfill-embeddings", dependencies=[Depends(_require_managed_token)])
def backfill_managed_embeddings(request: Request, limit: int = Query(default=32, ge=1, le=200)):
    store = get_managed_store(request.app)
    updated = store.backfill_degraded_embeddings(limit=limit)
    return {"backfilled": updated, "limit": limit}


@router.delete("/items/{ref_id:path}", dependencies=[Depends(_require_managed_token)])
def delete_managed_knowledge(
    ref_id: str,
    request: Request,
    scope: ScopeKind = Query(...),
    tenant_id: str | None = Query(default=None, min_length=1, max_length=64),
    project_id: str | None = Query(default=None, min_length=1, max_length=64),
):
    if not ref_id.strip() or len(ref_id) > MAX_REF_ID_CHARS:
        raise HTTPException(422, f"ref_id 不能为空且长度不得超过 {MAX_REF_ID_CHARS}")
    return _delete_managed_item(
        request,
        ref_id=ref_id,
        scope=scope,
        tenant_id=tenant_id,
        project_id=project_id,
    )
