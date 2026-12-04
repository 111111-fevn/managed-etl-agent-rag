"""FastAPI application for the ETL-Agent RAG Retrieval & Sync Gateway."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path
from typing import Annotated, Any, Awaitable, Callable, Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from . import __version__
from .clients import EtlControlPlaneClient, ProjectContext, RagKnowledgeClient
from .config import Settings
from .contract import contains_secret_pattern, content_digest
from .langfuse_tracer import LangfuseTracer
from .retrieval_service import (
    KnowledgeRetrievalService,
    RetrievalInput,
    build_retrieval_trace,
    extract_conversation_answers,
    extract_failed_gates_and_errors,
    extract_gate_error_details,
)
from .sync_service import KnowledgeSyncService, SyncCursorStore

logger = logging.getLogger(__name__)
_STATIC_DIR = Path(__file__).parent / "static"
_RESERVED_SYNC_REF_PREFIXES = ("profile:", "version:", "connection:", "rule:", "playbook:", "glossary_file:")
_MANUAL_GLOSSARY_PARENT_REF = "manual_glossary"
SafeIdPath = Annotated[str, PathParam(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: str = Field(min_length=1, max_length=64)
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=256)


class SyncBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kinds: list[Literal["metadata_profiles", "frozen_versions", "gate_rules"]] | None = None
    full_refresh: bool = False
    include_glossaries: bool = True


class GlossaryItemBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=2000)
    scope: Literal["project_scoped", "global_readonly"] = "project_scoped"
    source_kind: Literal["glossary", "engine_rule", "error_playbook"] = "glossary"


class GlossaryUpsertBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[GlossaryItemBody] = Field(min_length=1, max_length=50)


class DebugQueryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=4000)
    metadata: list[dict[str, Any]] = Field(default_factory=list)
    failed_gates: list[str] = Field(default_factory=list)
    error_codes: list[str] = Field(default_factory=list)
    top_k: int | None = Field(default=None, ge=1, le=12)
    debug: bool = True


class RagControlMixin(BaseModel):
    top_k: int | None = Field(default=None, ge=1, le=12)
    enable_rag: bool = True
    debug_trace: bool = False


class FusionWorkflowInput(RagControlMixin):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    requirement: str = Field(min_length=1, max_length=8000)
    metadata: list[dict[str, Any]] = Field(min_length=1, max_length=8)
    profile_id: str | None = Field(default=None, min_length=1, max_length=64)


class FusionResumeInput(RagControlMixin):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    answer: str = Field(min_length=1, max_length=2000)


class FusionRepairInput(RagControlMixin):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    profile_id: str | None = Field(default=None, min_length=1, max_length=64)


def _extract_cookies(request: Request) -> dict[str, str]:
    session = request.cookies.get("etl_session")
    return {"etl_session": session} if session else {}


def _forward_set_cookies(upstream_resp, target_response: Response) -> None:
    for header_val in upstream_resp.headers.get_list("set-cookie"):
        target_response.headers.append("set-cookie", header_val)


def create_app(
    settings: Settings | None = None,
    *,
    etl_client: EtlControlPlaneClient | None = None,
    rag_client: RagKnowledgeClient | None = None,
    cursor_store: SyncCursorStore | None = None,
) -> FastAPI:
    cfg = settings or Settings()
    etl = etl_client or EtlControlPlaneClient(cfg)
    rag = rag_client or RagKnowledgeClient(cfg)
    sync_service = KnowledgeSyncService(cfg, etl, rag, cursor_store=cursor_store)
    retrieval_service = KnowledgeRetrievalService(cfg, rag)
    tracer = LangfuseTracer(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        etl.open_async()
        rag.open_async()
        try:
            yield
        finally:
            tracer.flush()
            await etl.aclose()
            await rag.aclose()

    app = FastAPI(
        title="ETL-Agent + RAG 检索增强网关",
        version=__version__,
        description="负责表结构元数据增量同步、多租户混合检索、报错定向二次检索与上下文注入的中间层网关服务。",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.etl_client = etl
    app.state.rag_client = rag
    app.state.sync_service = sync_service
    app.state.retrieval_service = retrieval_service
    app.state.tracer = tracer

    @app.middleware("http")
    async def attach_request_id(request: Request, call_next):
        req_id = request.headers.get("X-Request-ID") or str(uuid4())
        request.state.request_id = req_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = req_id
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        safe_errors = [
            {"loc": list(err.get("loc", ())), "type": err.get("type", "validation_error"), "msg": err.get("msg", "")}
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "code": "validation_error",
                "detail": "请求参数不合法",
                "errors": safe_errors,
                "request_id": getattr(request.state, "request_id", ""),
            },
        )

    def _require_project_context(required_role: str | None = None, *, include_actor: bool = False):
        async def _dep(tenant_id: SafeIdPath, project_id: SafeIdPath, request: Request) -> ProjectContext:
            return await etl.averify_project_access(
                cookies=_extract_cookies(request),
                tenant_id=tenant_id,
                project_id=project_id,
                required_role=required_role,
                include_actor=include_actor,
                request_id=getattr(request.state, "request_id", None),
            )

        return Depends(_dep)

    ProjectCtx = _require_project_context()
    MakerCtx = _require_project_context(required_role="maker", include_actor=True)

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def workbench():
        html_path = _STATIC_DIR / "workbench.html"
        if not html_path.exists():
            return HTMLResponse("<h1>Fusion Orchestrator</h1><p>Open <a href='/docs'>/docs</a>.</p>")
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/api/v1/health", tags=["Health"])
    async def health():
        async def _probe_etl() -> bool:
            try:
                return bool((await etl.ahealth(timeout=2.5)).get("ok"))
            except Exception:
                return False

        async def _probe_rag() -> bool:
            try:
                return bool((await rag.ahealth(timeout=2.5)).get("ok"))
            except Exception:
                return False

        async def _probe_cursor_dir() -> bool:
            try:
                import anyio

                await anyio.to_thread.run_sync(sync_service.cursor_store.check_writable)
                return True
            except Exception:
                return False

        etl_ok, rag_ok, cursor_ok = await asyncio.gather(_probe_etl(), _probe_rag(), _probe_cursor_dir())
        return {
            "status": "ok" if (etl_ok and rag_ok and cursor_ok) else "degraded",
            "version": __version__,
            "contract_version": "knowledge-contract-v1",
            "etl_ok": etl_ok,
            "rag_ok": rag_ok,
            "sync_state_writable": cursor_ok,
        }

    # --- Thin Auth Passthrough (preserves real Maker / Checker identities in ETL) ---
    @app.post("/api/v1/auth/login", tags=["Auth Passthrough"])
    async def auth_login(body: LoginBody, request: Request, response: Response):
        upstream = await etl.alogin(
            {
                "tenant": body.tenant,
                "username": body.username,
                "password": body.password.get_secret_value(),
            },
            request_id=getattr(request.state, "request_id", None),
        )
        _forward_set_cookies(upstream, response)
        response.status_code = upstream.status_code
        try:
            return upstream.json()
        except Exception:
            return {"detail": upstream.text}

    @app.post("/api/v1/auth/logout", tags=["Auth Passthrough"])
    async def auth_logout(request: Request, response: Response):
        cookies = _extract_cookies(request)
        if not cookies:
            raise HTTPException(status_code=401, detail="缺少 ETL 会话 Cookie，请先登录")
        upstream = await etl.alogout(
            cookies,
            request_id=getattr(request.state, "request_id", None),
        )
        _forward_set_cookies(upstream, response)
        response.status_code = upstream.status_code
        try:
            return upstream.json()
        except Exception:
            return {"detail": upstream.text}

    @app.get("/api/v1/auth/me", tags=["Auth Passthrough"])
    async def auth_me(request: Request):
        cookies = _extract_cookies(request)
        if not cookies:
            raise HTTPException(status_code=401, detail="缺少 ETL 会话 Cookie，请先登录")
        req_id = getattr(request.state, "request_id", None)
        me_data = await etl.ame(cookies, request_id=req_id)
        tenant = me_data.get("tenant") if isinstance(me_data, dict) else None
        if not isinstance(tenant, dict) or not tenant.get("id"):
            return {**me_data, "projects": []}
        tenant_id = quote(str(tenant["id"]), safe="")
        projects_resp = await etl.arequest(
            "GET", f"/api/tenants/{tenant_id}/projects", cookies=cookies, request_id=req_id
        )
        projects = projects_resp.json() if projects_resp.status_code == 200 else []
        return {**me_data, "projects": projects}

    # --- Incremental Knowledge Sync & Glossary Management ---
    @app.post("/api/v1/tenants/{tenant_id}/projects/{project_id}/sync", tags=["Knowledge Sync"])
    async def sync_project(ctx: ProjectContext = ProjectCtx, body: SyncBody | None = None):
        req_body = body or SyncBody()
        return await sync_service.async_sync_project(
            ctx,
            kinds=req_body.kinds,
            full_refresh=req_body.full_refresh,
            include_glossaries=req_body.include_glossaries,
        )

    @app.post("/api/v1/tenants/{tenant_id}/projects/{project_id}/glossaries", tags=["Knowledge Sync"])
    async def upsert_glossaries(body: GlossaryUpsertBody, ctx: ProjectContext = ProjectCtx):
        if not set(ctx.roles).intersection({"maker", "project_admin", "security_checker"}):
            raise HTTPException(403, "仅项目授权成员（maker/project_admin/security_checker）可维护业务口径字典")
        upsert_items = []
        for item in body.items:
            if item.scope != "project_scoped":
                raise HTTPException(
                    403,
                    "项目级接口仅允许写入 project_scoped 业务口径，禁止写入跨租户 global_readonly 全局知识",
                )
            ref_id_clean = item.ref_id.strip()
            title_clean = item.title.strip()
            content_clean = item.content.strip()
            if not ref_id_clean or not title_clean or not content_clean:
                raise HTTPException(422, "业务口径字典的 ref_id、title 与 content 不能为空白")
            if ref_id_clean.startswith(_RESERVED_SYNC_REF_PREFIXES):
                raise HTTPException(
                    409,
                    f"禁止手工词典占用同步托管前缀（{ref_id_clean.split(':', 1)[0]}:），避免覆盖同步知识条目",
                )
            if (
                contains_secret_pattern(ref_id_clean)
                or contains_secret_pattern(title_clean)
                or contains_secret_pattern(content_clean)
            ):
                raise HTTPException(422, "业务口径字典命中凭据特征，已整批拒收")
            upsert_items.append(
                {
                    "ref_id": ref_id_clean,
                    "parent_ref_id": _MANUAL_GLOSSARY_PARENT_REF,
                    "source_kind": item.source_kind,
                    "scope": "project_scoped",
                    "tenant_id": ctx.tenant_id,
                    "project_id": ctx.project_id,
                    "title": title_clean,
                    "content": content_clean,
                    "content_sha256": content_digest(content_clean),
                    "metadata": {"origin": "fusion_glossary_api"},
                }
            )
        return await rag.aupsert(upsert_items, request_id=ctx.request_id)

    @app.delete("/api/v1/tenants/{tenant_id}/projects/{project_id}/glossaries/{ref_id:path}", tags=["Knowledge Sync"])
    async def delete_glossary_item(ref_id: str, ctx: ProjectContext = ProjectCtx):
        if not set(ctx.roles).intersection({"maker", "project_admin", "security_checker"}):
            raise HTTPException(403, "仅项目授权成员（maker/project_admin/security_checker）可删除业务口径字典")
        ref_id_clean = ref_id.strip()
        if not ref_id_clean or len(ref_id_clean) > 128:
            raise HTTPException(422, "ref_id 不能为空且长度不能超过 128")
        if ref_id_clean.startswith(_RESERVED_SYNC_REF_PREFIXES):
            raise HTTPException(409, "禁止通过手工词典接口删除系统自动同步的表结构或规则条目")
        res = await rag.adelete_item(
            ref_id=ref_id_clean,
            scope="project_scoped",
            tenant_id=ctx.tenant_id,
            project_id=ctx.project_id,
            request_id=ctx.request_id,
        )
        if not res.get("deleted"):
            raise HTTPException(404, "未找到对应的项目级业务词典条目")
        return res

    @app.get("/api/v1/tenants/{tenant_id}/projects/{project_id}/knowledge/items", tags=["Retrieval"])
    async def list_project_knowledge(
        ctx: ProjectContext = ProjectCtx,
        include_global: bool = Query(default=True),
    ):
        return await rag.alist_items(
            tenant_id=ctx.tenant_id,
            project_id=ctx.project_id,
            include_global=include_global,
            request_id=ctx.request_id,
        )

    @app.post("/api/v1/tenants/{tenant_id}/projects/{project_id}/knowledge/query", tags=["Retrieval"])
    async def debug_query_knowledge(body: DebugQueryBody, ctx: ProjectContext = ProjectCtx):
        has_errors = bool(body.failed_gates or body.error_codes)
        refs, trace = await retrieval_service.aretrieve(
            RetrievalInput.from_context(
                ctx,
                phase="repair" if has_errors else "design",
                requirement=body.query,
                metadata=body.metadata,
                failed_gates=tuple(body.failed_gates),
                error_codes=tuple(body.error_codes),
                top_k=body.top_k,
                debug=body.debug,
            )
        )
        return {"knowledge_refs": refs, "retrieval_trace": trace}

    async def _execute_studio_proxy(
        *,
        ctx: ProjectContext,
        body: RagControlMixin,
        phase: str,
        trace_name: str,
        trace_meta: dict[str, Any],
        etl_span_name: str,
        build_retrieval_input: Callable[[], Awaitable[RetrievalInput]],
        call_upstream: Callable[[dict[str, Any]], Awaitable[Any]],
        default_rag_span_name: str = "rag_retrieve",
    ) -> JSONResponse:
        trace_session = tracer.start_trace(
            trace_name,
            tenant_id=ctx.tenant_id,
            project_id=ctx.project_id,
            actor_username=ctx.actor_username,
            metadata={**trace_meta, "enable_rag": body.enable_rag, "request_id": ctx.request_id},
        )
        finished = False
        try:
            trace_session.record_span(
                "auth_verify",
                output={"authorized": True, "required_role": "maker", "cached": ctx.auth_cached},
                duration_ms=ctx.auth_ms,
            )
            knowledge_refs: list[dict[str, Any]] = []
            if body.enable_rag:
                retrieval_req = await build_retrieval_input()
                with trace_session.span_context(default_rag_span_name) as span:
                    knowledge_refs, retrieval_trace = await retrieval_service.aretrieve(retrieval_req)
                    if default_rag_span_name == "error_re_retrieve" and not retrieval_trace["error_re_retrieval_triggered"]:
                        span.name = "rag_retrieve"
                    span_meta: dict[str, Any] = {
                        "retrieval_mode": retrieval_trace["retrieval_mode"],
                        "rerank_mode": retrieval_trace["rerank_mode"],
                    }
                    if retrieval_trace["failed_gates"] or retrieval_trace["error_codes"]:
                        span_meta["failed_gates"] = retrieval_trace["failed_gates"]
                        span_meta["error_codes"] = retrieval_trace["error_codes"]
                    span.metadata = span_meta
                    span.output = {
                        "retrieval_ms": retrieval_trace["retrieval_ms"],
                        "injected_count": retrieval_trace["injected_count"],
                        "citation_refs": [c["ref_id"] for c in retrieval_trace["citations"]],
                    }
            else:
                retrieval_trace = build_retrieval_trace(phase=phase, debug=body.debug_trace)

            etl_payload = body.model_dump(exclude={"top_k", "enable_rag", "debug_trace"}, exclude_none=True)
            etl_payload["knowledge_refs"] = knowledge_refs
            with trace_session.span_context(etl_span_name) as etl_span:
                upstream = await call_upstream(etl_payload)
                etl_span.output = {"http_status": upstream.status_code}
            resp = _wrap_proxy_response(upstream, retrieval_trace, trace_session)
            finished = True
            return resp
        finally:
            if not finished:
                trace_session.finish(output={"aborted": True})

    # --- Knowledge-Augmented Design / Resume / Repair Proxy ---
    @app.get("/api/v1/tenants/{tenant_id}/projects/{project_id}/studio/workflows", tags=["Studio Proxy"])
    async def proxy_list_workflows(ctx: ProjectContext = ProjectCtx):
        return await etl.alist_workflows(ctx)

    @app.get(
        "/api/v1/tenants/{tenant_id}/projects/{project_id}/studio/workflows/{workflow_id}",
        tags=["Studio Proxy"],
    )
    async def proxy_get_workflow(workflow_id: SafeIdPath, ctx: ProjectContext = ProjectCtx):
        return await etl.aget_workflow(ctx, workflow_id)

    @app.post("/api/v1/tenants/{tenant_id}/projects/{project_id}/studio/workflows", tags=["Studio Proxy"])
    async def proxy_create_workflow(body: FusionWorkflowInput, ctx: ProjectContext = MakerCtx):
        async def _build_input() -> RetrievalInput:
            return RetrievalInput.from_context(
                ctx,
                phase="design",
                requirement=body.requirement,
                metadata=body.metadata,
                top_k=body.top_k,
                debug=body.debug_trace,
            )

        return await _execute_studio_proxy(
            ctx=ctx,
            body=body,
            phase="design",
            trace_name="etl_agent.design",
            trace_meta={"workflow_name": body.name},
            etl_span_name="etl_create_workflow",
            build_retrieval_input=_build_input,
            call_upstream=lambda payload: etl.acreate_workflow(ctx, payload=payload),
        )

    @app.post(
        "/api/v1/tenants/{tenant_id}/projects/{project_id}/studio/workflows/{workflow_id}/resume",
        tags=["Studio Proxy"],
    )
    async def proxy_resume_workflow(
        workflow_id: SafeIdPath,
        body: FusionResumeInput,
        ctx: ProjectContext = MakerCtx,
    ):
        async def _build_input() -> RetrievalInput:
            current = await etl.aget_workflow(ctx, workflow_id)
            history_notes = extract_conversation_answers(current.get("conversation_history"))
            return RetrievalInput.from_context(
                ctx,
                phase="resume",
                requirement=str(current.get("requirement") or ""),
                metadata=current.get("metadata_refs") or [],
                answer=body.answer,
                conversation_notes=history_notes,
                top_k=body.top_k,
                debug=body.debug_trace,
            )

        return await _execute_studio_proxy(
            ctx=ctx,
            body=body,
            phase="resume",
            trace_name="etl_agent.resume",
            trace_meta={"workflow_id": workflow_id},
            etl_span_name="etl_resume_workflow",
            build_retrieval_input=_build_input,
            call_upstream=lambda payload: etl.aresume_workflow(ctx, workflow_id, payload=payload),
        )

    @app.post(
        "/api/v1/tenants/{tenant_id}/projects/{project_id}/studio/workflows/{workflow_id}/repair",
        tags=["Studio Proxy"],
    )
    async def proxy_repair_workflow(
        workflow_id: SafeIdPath,
        body: FusionRepairInput,
        ctx: ProjectContext = MakerCtx,
    ):
        async def _build_input() -> RetrievalInput:
            current = await etl.aget_workflow(ctx, workflow_id)
            assessment = current.get("assessment")
            failed_gates, error_codes = extract_failed_gates_and_errors(assessment)
            error_details = extract_gate_error_details(assessment)
            candidate_plan = current.get("plan") if isinstance(current.get("plan"), dict) else None
            return RetrievalInput.from_context(
                ctx,
                phase="repair",
                requirement=str(current.get("requirement") or ""),
                metadata=current.get("metadata_refs") or [],
                candidate_plan=candidate_plan,
                error_details=error_details,
                failed_gates=tuple(failed_gates),
                error_codes=tuple(error_codes),
                top_k=body.top_k,
                debug=body.debug_trace,
            )

        return await _execute_studio_proxy(
            ctx=ctx,
            body=body,
            phase="repair",
            trace_name="etl_agent.repair",
            trace_meta={"workflow_id": workflow_id},
            etl_span_name="etl_repair_workflow",
            build_retrieval_input=_build_input,
            call_upstream=lambda payload: etl.arepair_workflow(ctx, workflow_id, payload=payload),
            default_rag_span_name="error_re_retrieve",
        )

    @app.get("/api/v1/evals/latest", tags=["Evaluations"])
    async def latest_eval_summary():
        reports_dir = Path(cfg.fusion_eval_reports_dir)
        if not reports_dir.is_absolute():
            reports_dir = (Path.cwd() / reports_dir).resolve()
        if not reports_dir.exists():
            return {"available": False, "runs": []}

        loaded: list[tuple[str, float, str, dict[str, Any]]] = []
        for path in reports_dir.glob("*/comparison_report.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                mtime = path.stat().st_mtime
                generated_at = str(data.get("generated_at_utc") or "")
                loaded.append((generated_at, mtime, path.parent.name, data))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Skipping unreadable eval report %s: %s", path, exc)
                continue

        if not loaded:
            return {"available": False, "runs": []}

        loaded.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
        _, _, latest_run_id, latest_data = loaded[0]
        return {
            "available": True,
            "latest_run_id": latest_run_id,
            "latest": latest_data,
            "runs": [entry[2] for entry in loaded[:10]],
        }

    return app


def _wrap_proxy_response(upstream, retrieval_trace: dict[str, Any], trace_session) -> JSONResponse:
    try:
        etl_body = upstream.json()
    except Exception:
        etl_body = {"detail": upstream.text}

    wf_status = etl_body.get("status") if isinstance(etl_body, dict) else None
    lf_info = trace_session.finish(
        output={"http_status": upstream.status_code, "workflow_status": wf_status},
        scores={
            "retrieval_ms": float(retrieval_trace.get("retrieval_ms") or 0.0),
            "injected_citations": float(retrieval_trace.get("injected_count") or 0),
        },
    )
    retrieval_trace["langfuse_trace_id"] = lf_info["trace_id"]
    retrieval_trace["langfuse_active"] = lf_info["langfuse_enabled"]

    return JSONResponse(
        status_code=upstream.status_code,
        content={
            "etl_response": etl_body,
            "retrieval_trace": retrieval_trace,
        },
    )
