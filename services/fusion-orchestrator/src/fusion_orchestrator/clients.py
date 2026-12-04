"""Pooled async/sync HTTP clients for the ETL backend and RAG knowledge service."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
from http.cookiejar import CookieJar
from threading import Lock
from time import monotonic, perf_counter
from typing import Any
from urllib.parse import quote

import anyio
from fastapi import HTTPException
import httpx

from .config import Settings


class _StatelessCookieJar(CookieJar):
    """No-op CookieJar preventing shared httpx pools from persisting Set-Cookie across users."""

    def extract_cookies(self, response, request) -> None:  # type: ignore[override]
        return None

    def set_cookie(self, cookie) -> None:  # type: ignore[override]
        return None

    def add_cookie_header(self, request) -> None:  # type: ignore[override]
        return None


def _q(segment: str) -> str:
    return quote(str(segment), safe="")


class UpstreamClientError(HTTPException):
    pass


@dataclass(frozen=True)
class ProjectContext:
    """Verified immutable project-scoped caller context injected via FastAPI Depends."""

    tenant_id: str
    project_id: str
    cookies: dict[str, str]
    actor_username: str | None = None
    roles: tuple[str, ...] = ()
    request_id: str | None = None
    auth_ms: float = 0.0
    auth_cached: bool = False


@dataclass(frozen=True)
class _CachedPermission:
    expires_at: float
    roles: tuple[str, ...]
    actor_username: str | None


class _AuthPermissionCache:
    """Bounded short-TTL permission cache keyed by SHA-256(session_cookie) + tenant_id + project_id."""

    def __init__(self, *, ttl_seconds: float, max_entries: int):
        self._ttl = max(0.0, float(ttl_seconds))
        self._max_entries = max(16, int(max_entries))
        self._lock = Lock()
        self._entries: dict[tuple[str, str, str], _CachedPermission] = {}

    @staticmethod
    def _hash_session(cookies: dict[str, str]) -> str | None:
        raw = cookies.get("etl_session")
        if not raw:
            return None
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(
        self,
        *,
        cookies: dict[str, str],
        tenant_id: str,
        project_id: str,
        include_actor: bool,
    ) -> _CachedPermission | None:
        if self._ttl <= 0.0:
            return None
        token_hash = self._hash_session(cookies)
        if token_hash is None:
            return None
        now = monotonic()
        key = (token_hash, tenant_id, project_id)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.expires_at <= now:
                self._entries.pop(key, None)
                return None
            if include_actor and entry.actor_username is None:
                return None
            return entry

    def put(
        self,
        *,
        cookies: dict[str, str],
        tenant_id: str,
        project_id: str,
        roles: tuple[str, ...],
        actor_username: str | None,
    ) -> None:
        if self._ttl <= 0.0:
            return
        token_hash = self._hash_session(cookies)
        if token_hash is None:
            return
        now = monotonic()
        key = (token_hash, tenant_id, project_id)
        with self._lock:
            existing = self._entries.get(key)
            merged_actor = actor_username if actor_username is not None else (existing.actor_username if existing else None)
            if len(self._entries) >= self._max_entries and key not in self._entries:
                expired_keys = [k for k, v in self._entries.items() if v.expires_at <= now]
                for k in expired_keys:
                    self._entries.pop(k, None)
                if len(self._entries) >= self._max_entries:
                    oldest_key = min(self._entries, key=lambda k: self._entries[k].expires_at)
                    self._entries.pop(oldest_key, None)
            self._entries[key] = _CachedPermission(
                expires_at=now + self._ttl,
                roles=roles,
                actor_username=merged_actor,
            )

    def invalidate_session(self, cookies: dict[str, str]) -> None:
        token_hash = self._hash_session(cookies)
        if token_hash is None:
            return
        with self._lock:
            stale = [k for k in self._entries if k[0] == token_hash]
            for k in stale:
                self._entries.pop(k, None)


class _BaseHttpClient:
    """Shared async/sync pooled httpx transport with explicit trust_env=False and test injection."""

    _upstream_label: str = "上游服务"

    def __init__(
        self,
        settings: Settings,
        *,
        base_url: str,
        client: httpx.Client | None = None,
        async_client: httpx.AsyncClient | None = None,
    ):
        self.settings = settings
        self._base_url = base_url.rstrip("/")
        self._injected_sync = client
        self._injected_async = async_client
        self._sync_pool: httpx.Client | None = None
        self._async_pool: httpx.AsyncClient | None = None

    def open_async(self) -> None:
        if self._injected_async is None and self._injected_sync is None and self._async_pool is None:
            self._async_pool = httpx.AsyncClient(
                timeout=self.settings.http_timeout_seconds,
                follow_redirects=False,
                trust_env=False,
                cookies=_StatelessCookieJar(),
            )

    async def aclose(self) -> None:
        if self._async_pool is not None:
            await self._async_pool.aclose()
            self._async_pool = None
        if self._sync_pool is not None:
            self._sync_pool.close()
            self._sync_pool = None

    def _get_sync_client(self) -> httpx.Client:
        if self._injected_sync is not None:
            return self._injected_sync
        if self._sync_pool is None:
            self._sync_pool = httpx.Client(
                timeout=self.settings.http_timeout_seconds,
                follow_redirects=False,
                trust_env=False,
                cookies=_StatelessCookieJar(),
            )
        return self._sync_pool

    def _request_raw(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        url = f"{self._base_url}{path}"
        try:
            client = self._get_sync_client()
            kwargs: dict[str, Any] = {"headers": headers, "params": params, "json": json_body}
            if timeout is not None and self._injected_sync is None:
                kwargs["timeout"] = timeout
            return client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise UpstreamClientError(
                status_code=502,
                detail=f"无法连接{self._upstream_label}：{exc.__class__.__name__}",
            ) from None

    async def _arequest_raw(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        url = f"{self._base_url}{path}"
        try:
            if self._injected_async is not None:
                return await self._injected_async.request(
                    method, url, headers=headers, params=params, json=json_body
                )
            if self._injected_sync is not None:
                return await anyio.to_thread.run_sync(
                    lambda: self._injected_sync.request(
                        method, url, headers=headers, params=params, json=json_body
                    )
                )
            self.open_async()
            assert self._async_pool is not None
            kwargs: dict[str, Any] = {"headers": headers, "params": params, "json": json_body}
            if timeout is not None:
                kwargs["timeout"] = timeout
            return await self._async_pool.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise UpstreamClientError(
                status_code=502,
                detail=f"无法连接{self._upstream_label}：{exc.__class__.__name__}",
            ) from None


class EtlControlPlaneClient(_BaseHttpClient):
    """Thin client forwarding the caller's exact ETL session cookie (zero privilege escalation)."""

    _upstream_label = " ETL 后端服务"

    def __init__(
        self,
        settings: Settings,
        client: httpx.Client | None = None,
        async_client: httpx.AsyncClient | None = None,
    ):
        super().__init__(settings, base_url=settings.etl_base_url, client=client, async_client=async_client)
        self._auth_cache = _AuthPermissionCache(
            ttl_seconds=settings.fusion_auth_cache_ttl_seconds,
            max_entries=settings.fusion_auth_cache_max_entries,
        )

    def invalidate_session(self, cookies: dict[str, str]) -> None:
        self._auth_cache.invalidate_session(cookies)

    @staticmethod
    def _build_headers(
        cookies: dict[str, str] | None,
        request_id: str | None = None,
    ) -> dict[str, str] | None:
        headers: dict[str, str] = {}
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        if request_id:
            headers["X-Request-ID"] = request_id
        return headers or None

    async def arequest(
        self,
        method: str,
        path: str,
        *,
        cookies: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
        request_id: str | None = None,
    ) -> httpx.Response:
        return await self._arequest_raw(
            method,
            path,
            headers=self._build_headers(cookies, request_id),
            params=params,
            json_body=json_body,
            timeout=timeout,
        )

    async def alogin(self, payload: dict[str, Any], *, request_id: str | None = None) -> httpx.Response:
        return await self.arequest("POST", "/api/login", json_body=payload, request_id=request_id)

    async def alogout(self, cookies: dict[str, str], *, request_id: str | None = None) -> httpx.Response:
        self._auth_cache.invalidate_session(cookies)
        return await self.arequest("POST", "/api/logout", cookies=cookies, request_id=request_id)

    async def ame(self, cookies: dict[str, str], *, request_id: str | None = None) -> dict[str, Any]:
        resp = await self.arequest("GET", "/api/me", cookies=cookies, request_id=request_id)
        if resp.status_code != 200:
            raise _relay_error(resp, "ETL 身份校验失败")
        return resp.json()

    async def averify_project_access(
        self,
        *,
        cookies: dict[str, str],
        tenant_id: str,
        project_id: str,
        required_role: str | None = None,
        include_actor: bool = False,
        request_id: str | None = None,
    ) -> ProjectContext:
        if not cookies:
            raise HTTPException(status_code=401, detail="缺少登录会话 Cookie，请先登录")

        cached = self._auth_cache.get(
            cookies=cookies,
            tenant_id=tenant_id,
            project_id=project_id,
            include_actor=include_actor,
        )
        if cached is not None:
            if required_role and required_role not in cached.roles:
                raise HTTPException(status_code=403, detail=f"当前账号缺少所需项目角色：{required_role}")
            return ProjectContext(
                tenant_id=tenant_id,
                project_id=project_id,
                cookies=dict(cookies),
                actor_username=cached.actor_username,
                roles=cached.roles,
                request_id=request_id,
                auth_ms=0.0,
                auth_cached=True,
            )

        started = perf_counter()
        projects_coro = self.arequest(
            "GET",
            f"/api/tenants/{_q(tenant_id)}/projects",
            cookies=cookies,
            request_id=request_id,
        )
        me_resp: httpx.Response | BaseException | None = None
        if include_actor:
            resp, me_resp = await asyncio.gather(
                projects_coro,
                self.arequest("GET", "/api/me", cookies=cookies, request_id=request_id),
                return_exceptions=True,
            )
            if isinstance(resp, BaseException):
                raise resp
        else:
            resp = await projects_coro

        if resp.status_code in (401, 403, 404):
            self._auth_cache.invalidate_session(cookies)
            raise _relay_error(resp, "无权访问目标租户或项目")
        if resp.status_code != 200:
            raise _relay_error(resp, "项目权限校验异常")
        projects = resp.json()
        matched = next((p for p in projects if p.get("id") == project_id), None)
        if matched is None:
            raise HTTPException(status_code=403, detail="当前账号无权访问该项目，已拒绝检索知识库")
        roles = tuple(str(r) for r in (matched.get("roles") or []))

        actor_username: str | None = None
        if isinstance(matched.get("actor_username"), str):
            actor_username = matched["actor_username"]
        elif isinstance(me_resp, httpx.Response) and me_resp.status_code == 200:
            try:
                me_json = me_resp.json()
                user_obj = me_json.get("user") if isinstance(me_json, dict) else None
                if isinstance(user_obj, dict) and isinstance(user_obj.get("username"), str):
                    actor_username = user_obj["username"]
            except Exception:
                actor_username = None

        self._auth_cache.put(
            cookies=cookies,
            tenant_id=tenant_id,
            project_id=project_id,
            roles=roles,
            actor_username=actor_username,
        )

        if required_role and required_role not in roles:
            raise HTTPException(status_code=403, detail=f"当前账号缺少所需项目角色：{required_role}")

        auth_ms = round((perf_counter() - started) * 1000.0, 2)
        return ProjectContext(
            tenant_id=tenant_id,
            project_id=project_id,
            cookies=dict(cookies),
            actor_username=actor_username,
            roles=roles,
            request_id=request_id,
            auth_ms=auth_ms,
            auth_cached=False,
        )

    async def aexport_knowledge(
        self,
        ctx: ProjectContext,
        *,
        kinds: list[str] | None = None,
        updated_after: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if kinds:
            params["kinds"] = ",".join(kinds)
        if updated_after:
            params["updated_after"] = updated_after
        resp = await self.arequest(
            "GET",
            f"/api/tenants/{_q(ctx.tenant_id)}/projects/{_q(ctx.project_id)}/knowledge-exports",
            cookies=ctx.cookies,
            params=params,
            request_id=ctx.request_id,
        )
        if resp.status_code != 200:
            raise _relay_error(resp, "拉取 ETL 脱敏知识导出失败")
        return resp.json()

    async def alist_workflows(self, ctx: ProjectContext) -> list[dict[str, Any]]:
        resp = await self.arequest(
            "GET",
            f"/api/tenants/{_q(ctx.tenant_id)}/projects/{_q(ctx.project_id)}/studio/workflows",
            cookies=ctx.cookies,
            request_id=ctx.request_id,
        )
        if resp.status_code != 200:
            raise _relay_error(resp, "读取 ETL 设计任务列表失败")
        return resp.json()

    async def aget_workflow(self, ctx: ProjectContext, workflow_id: str) -> dict[str, Any]:
        resp = await self.arequest(
            "GET",
            f"/api/tenants/{_q(ctx.tenant_id)}/projects/{_q(ctx.project_id)}/studio/workflows/{_q(workflow_id)}",
            cookies=ctx.cookies,
            request_id=ctx.request_id,
        )
        if resp.status_code != 200:
            raise _relay_error(resp, "读取 ETL 设计会话失败")
        return resp.json()

    async def acreate_workflow(self, ctx: ProjectContext, payload: dict[str, Any]) -> httpx.Response:
        return await self.arequest(
            "POST",
            f"/api/tenants/{_q(ctx.tenant_id)}/projects/{_q(ctx.project_id)}/studio/workflows",
            cookies=ctx.cookies,
            json_body=payload,
            request_id=ctx.request_id,
        )

    async def aresume_workflow(self, ctx: ProjectContext, workflow_id: str, payload: dict[str, Any]) -> httpx.Response:
        return await self.arequest(
            "POST",
            f"/api/tenants/{_q(ctx.tenant_id)}/projects/{_q(ctx.project_id)}/studio/workflows/{_q(workflow_id)}/resume",
            cookies=ctx.cookies,
            json_body=payload,
            request_id=ctx.request_id,
        )

    async def arepair_workflow(self, ctx: ProjectContext, workflow_id: str, payload: dict[str, Any]) -> httpx.Response:
        return await self.arequest(
            "POST",
            f"/api/tenants/{_q(ctx.tenant_id)}/projects/{_q(ctx.project_id)}/studio/workflows/{_q(workflow_id)}/repair",
            cookies=ctx.cookies,
            json_body=payload,
            request_id=ctx.request_id,
        )

    async def ahealth(self, *, timeout: float = 2.5) -> dict[str, Any]:
        resp = await self.arequest("GET", "/api/health", timeout=timeout)
        return {"status_code": resp.status_code, "ok": resp.status_code == 200}


class RagKnowledgeClient(_BaseHttpClient):
    """Pooled service-to-service client for rag-knowledge /api/managed-knowledge/*."""

    _upstream_label = " RAG 知识库服务"

    def __init__(
        self,
        settings: Settings,
        client: httpx.Client | None = None,
        async_client: httpx.AsyncClient | None = None,
    ):
        super().__init__(settings, base_url=settings.rag_base_url, client=client, async_client=async_client)

    def _headers(self, request_id: str | None = None) -> dict[str, str]:
        headers = {
            "X-Managed-Token": self.settings.managed_knowledge_token.get_secret_value(),
            "Content-Type": "application/json",
        }
        if request_id:
            headers["X-Request-ID"] = request_id
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
        request_id: str | None = None,
    ) -> httpx.Response:
        return self._request_raw(
            method,
            path,
            headers=self._headers(request_id),
            params=params,
            json_body=json_body,
            timeout=timeout,
        )

    async def arequest(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
        request_id: str | None = None,
    ) -> httpx.Response:
        return await self._arequest_raw(
            method,
            path,
            headers=self._headers(request_id),
            params=params,
            json_body=json_body,
            timeout=timeout,
        )

    async def aupsert(
        self,
        items: list[dict[str, Any]],
        *,
        prune_parent_refs: list[str] = (),
        request_id: str | None = None,
    ) -> dict[str, Any]:
        resp = await self.arequest(
            "POST",
            "/api/managed-knowledge/upsert",
            json_body={"items": items, "prune_parent_refs": list(prune_parent_refs)},
            request_id=request_id,
        )
        if resp.status_code != 200:
            raise _relay_error(resp, "写入 RAG 受管知识库失败")
        return resp.json()

    async def aprune(
        self,
        *,
        scope: str,
        tenant_id: str | None,
        project_id: str | None,
        parent_ref_id: str,
        active_ref_ids: list[str],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        resp = await self.arequest(
            "POST",
            "/api/managed-knowledge/prune",
            json_body={
                "scope": scope,
                "tenant_id": tenant_id if scope == "project_scoped" else None,
                "project_id": project_id if scope == "project_scoped" else None,
                "parent_ref_id": parent_ref_id,
                "active_ref_ids": list(active_ref_ids),
            },
            request_id=request_id,
        )
        if resp.status_code != 200:
            raise _relay_error(resp, "对账裁剪 RAG 受管知识库旧分片失败")
        return resp.json()

    async def aquery(self, payload: dict[str, Any], *, request_id: str | None = None) -> dict[str, Any]:
        resp = await self.arequest("POST", "/api/managed-knowledge/query", json_body=payload, request_id=request_id)
        if resp.status_code != 200:
            raise _relay_error(resp, "检索 RAG 受管知识库失败")
        return resp.json()

    async def alist_items(
        self,
        *,
        tenant_id: str,
        project_id: str,
        include_global: bool = True,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        resp = await self.arequest(
            "GET",
            "/api/managed-knowledge/items",
            params={"tenant_id": tenant_id, "project_id": project_id, "include_global": str(include_global).lower()},
            request_id=request_id,
        )
        if resp.status_code != 200:
            raise _relay_error(resp, "查询 RAG 知识条目失败")
        return resp.json()

    async def adelete_item(
        self,
        *,
        ref_id: str,
        scope: str,
        tenant_id: str | None = None,
        project_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"ref_id": ref_id, "scope": scope}
        if scope == "project_scoped":
            params["tenant_id"] = tenant_id
            params["project_id"] = project_id
        resp = await self.arequest(
            "DELETE",
            "/api/managed-knowledge/items",
            params=params,
            request_id=request_id,
        )
        if resp.status_code == 404:
            return {"deleted": False, "ref_id": ref_id, "scope": scope}
        if resp.status_code != 200:
            raise _relay_error(resp, "删除 RAG 受管知识分片失败")
        return resp.json()

    async def ahealth(self, *, timeout: float = 2.5) -> dict[str, Any]:
        resp = await self.arequest("GET", "/api/managed-knowledge/health", timeout=timeout)
        return {
            "status_code": resp.status_code,
            "ok": resp.status_code == 200,
            "body": resp.json() if resp.status_code == 200 else None,
        }

    # --- Sync methods (used by evals & offline benchmark runner) ---
    def upsert(self, items: list[dict[str, Any]], *, prune_parent_refs: list[str] = ()) -> dict[str, Any]:
        resp = self._request(
            "POST",
            "/api/managed-knowledge/upsert",
            json_body={"items": items, "prune_parent_refs": list(prune_parent_refs)},
        )
        if resp.status_code != 200:
            raise _relay_error(resp, "写入 RAG 受管知识库失败")
        return resp.json()

    def query(self, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self._request("POST", "/api/managed-knowledge/query", json_body=payload)
        if resp.status_code != 200:
            raise _relay_error(resp, "检索 RAG 受管知识库失败")
        return resp.json()


def _relay_error(resp: httpx.Response, fallback_detail: str) -> HTTPException:
    detail: Any = fallback_detail
    try:
        data = resp.json()
        if isinstance(data, dict) and "detail" in data:
            detail = data["detail"]
    except Exception:
        pass
    return HTTPException(status_code=resp.status_code, detail=detail)
