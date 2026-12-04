"""Unit and integration tests for fusion-orchestrator (sync, authz fail-closed, error re-retrieval)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from fusion_orchestrator.app import create_app
from fusion_orchestrator.clients import EtlControlPlaneClient, RagKnowledgeClient
from fusion_orchestrator.config import Settings
from fusion_orchestrator.contract import assemble_knowledge_refs, content_digest
from fusion_orchestrator.splitter import split_export_item
from fusion_orchestrator.sync_service import SyncCursorStore


@pytest.fixture(autouse=True)
def _isolate_local_env(monkeypatch):
    """Prevent developer .env Langfuse/embedding settings from leaking into unit tests."""
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "")


class _StubEtlTransport(httpx.BaseTransport):
    """In-process stub simulating ETL control plane HTTP contract."""

    def __init__(self):
        self.received_workflows: list[dict[str, Any]] = []
        self.received_repairs: list[dict[str, Any]] = []
        self.export_calls: list[dict[str, Any]] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie", "")
        path = request.url.path
        if path == "/api/health":
            return httpx.Response(200, json={"status": "ok"})
        if "etl_session=valid-maker" not in cookie and "etl_session=other-tenant" not in cookie:
            return httpx.Response(401, json={"detail": "未登录"})

        if path == "/api/tenants/tenant-a/projects":
            if "etl_session=other-tenant" in cookie:
                return httpx.Response(403, json={"detail": "跨租户越权"})
            return httpx.Response(
                200,
                json=[{"id": "proj-1", "slug": "demo", "name": "Demo", "roles": ["maker", "project_admin"]}],
            )
        if path == "/api/tenants/tenant-a/projects/proj-1/knowledge-exports":
            kinds_param = request.url.params.get("kinds")
            requested_kinds = set(kinds_param.split(",")) if kinds_param else {"metadata_profiles", "frozen_versions", "gate_rules"}
            updated_after = request.url.params.get("updated_after")
            self.export_calls.append({"kinds": kinds_param, "updated_after": updated_after})
            all_items = [
                {
                    "ref_id": "profile:prof-1",
                    "export_kind": "metadata_profiles",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "updated_at": "2026-12-02T00:00:00+00:00",
                    "title": "mysql:orders (source)",
                    "metadata": {"connection_id": "conn-1", "profile_id": "prof-1"},
                    "payload": {
                        "connection_id": "conn-1",
                        "profile_id": "prof-1",
                        "name": "orders",
                        "kind": "mysql",
                        "direction": "source",
                        "resource_id": "mysql-demo",
                        "tables": [
                            {
                                "name": "ods_orders",
                                "columns": [
                                    {"name": "order_id", "type": "BIGINT", "nullable": False, "key": "PRI"},
                                    {"name": "customer_note", "type": "VARCHAR(255)", "nullable": True},
                                ],
                            }
                        ],
                    },
                    "content": "{}",
                    "content_sha256": content_digest("{}"),
                },
                {
                    "ref_id": "playbook:gate-errors:diagnostics",
                    "export_kind": "gate_rules",
                    "source_kind": "error_playbook",
                    "scope": "global_readonly",
                    "tenant_id": None,
                    "project_id": None,
                    "updated_at": "2026-12-02T00:00:00+00:00",
                    "title": "确定性门禁与质量规则常见错误码排障手册",
                    "metadata": {},
                    "payload": {
                        "error_codes": {
                            "nullability": "可空源列映射到非空目标列缺少 quality.not_null 规则",
                            "budget_exceeded": "预算超出上限 max_rows<=100000",
                        }
                    },
                    "content": "{}",
                    "content_sha256": content_digest("{}"),
                },
            ]
            items = [
                it
                for it in all_items
                if it["export_kind"] in requested_kinds
                and (not updated_after or it["updated_at"] > updated_after)
            ]
            counts = {k: sum(1 for it in items if it["export_kind"] == k) for k in requested_kinds}
            next_cur = max((it["updated_at"] for it in items), default=updated_after)
            return httpx.Response(
                200,
                json={
                    "contract_version": "knowledge-contract-v1",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "next_cursor": next_cur,
                    "counts": counts,
                    "items": items,
                },
            )
        if path == "/api/tenants/tenant-a/projects/proj-1/studio/workflows" and request.method == "POST":
            body = request.read().decode("utf-8")
            import json

            parsed = json.loads(body)
            self.received_workflows.append(parsed)
            return httpx.Response(201, json={"id": "wf-1", "status": "ready", "revision": 1})
        if path == "/api/tenants/tenant-a/projects/proj-1/studio/workflows/wf-1" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "wf-1",
                    "requirement": "同步 ods_orders 到 dwd_orders",
                    "metadata_refs": [{"profile_id": "prof-1", "table": "ods_orders"}],
                    "assessment": {
                        "passed": False,
                        "gates": [
                            {"gate": "quality", "passed": False, "errors": [{"code": "nullability"}]},
                        ],
                    },
                },
            )
        if path == "/api/tenants/tenant-a/projects/proj-1/studio/workflows/wf-1/repair" and request.method == "POST":
            import json

            parsed = json.loads(request.read().decode("utf-8"))
            self.received_repairs.append(parsed)
            return httpx.Response(200, json={"id": "wf-1", "status": "ready", "revision": 2})
        return httpx.Response(404, json={"detail": f"Unhandled stub path {path}"})


def test_split_export_item_per_table_and_error_code():
    gate_item = {
        "ref_id": "playbook:gate-errors:diagnostics",
        "export_kind": "gate_rules",
        "source_kind": "error_playbook",
        "scope": "global_readonly",
        "tenant_id": None,
        "project_id": None,
        "title": "错误码手册",
        "payload": {"error_codes": {"nullability": "补 not_null", "budget_exceeded": "降低预算"}},
    }
    chunks, parents = split_export_item(gate_item)
    assert parents == ["playbook:gate-errors:diagnostics"]
    assert {c["ref_id"] for c in chunks} == {
        "playbook:gate-errors#nullability",
        "playbook:gate-errors#budget_exceeded",
    }


def test_assemble_knowledge_refs_drops_secrets_and_cross_tenant():
    refs, citations, dropped = assemble_knowledge_refs(
        [
            {
                "ref_id": "ok-1",
                "source_kind": "glossary",
                "scope": "global_readonly",
                "tenant_id": None,
                "project_id": None,
                "title": "Valid",
                "content": "Safe glossary text",
            },
            {
                "ref_id": "bad-secret",
                "source_kind": "glossary",
                "scope": "global_readonly",
                "tenant_id": None,
                "project_id": None,
                "title": "Secret",
                "content": "api_key=sk-1234567890abcdef1234",
            },
            {
                "ref_id": "bad-tenant",
                "source_kind": "metadata_summary",
                "scope": "project_scoped",
                "tenant_id": "tenant-other",
                "project_id": "proj-1",
                "title": "Wrong tenant",
                "content": "Leaked",
            },
        ],
        tenant_id="tenant-a",
        project_id="proj-1",
    )
    assert [r["ref_id"] for r in refs] == ["ok-1"]
    assert len(citations) == 1
    assert {d["reason"] for d in dropped} == {"secret_pattern_detected", "cross_tenant_or_project_mismatch"}


def test_full_sync_authz_and_error_re_retrieval(tmp_path: Path):
    import sys

    rag_src = Path(__file__).resolve().parents[2] / "rag-knowledge" / "src"
    if str(rag_src) not in sys.path:
        sys.path.insert(0, str(rag_src))
    from knowledge_platform.app import create_app as create_rag_app
    from knowledge_platform.config import Settings as RagSettings

    managed_token = "fusion-test-managed-token-0123456789abcdef"
    rag_app = create_rag_app(
        RagSettings(
            database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
            jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
            managed_knowledge_token=managed_token,
            managed_knowledge_storage="memory",
        )
    )

    etl_stub = _StubEtlTransport()
    etl_http = httpx.Client(transport=etl_stub)
    rag_http = TestClient(rag_app, base_url="http://rag.test")

    glossary_dir = Path(__file__).resolve().parents[1] / "config" / "glossaries"
    settings = Settings(
        etl_base_url="http://etl.test",
        rag_base_url="http://rag.test",
        managed_knowledge_token=managed_token,
        fusion_sync_state_path=str(tmp_path / "sync_state.json"),
        fusion_glossary_dir=str(glossary_dir),
    )
    app = create_app(
        settings,
        etl_client=EtlControlPlaneClient(settings, client=etl_http),
        rag_client=RagKnowledgeClient(settings, client=rag_http),
        cursor_store=SyncCursorStore(tmp_path / "sync_state.json"),
    )
    client = TestClient(app)

    # 1. Fail-closed authz: no cookie -> 401; wrong tenant cookie -> 403
    assert client.post("/api/v1/tenants/tenant-a/projects/proj-1/sync").status_code == 401
    assert (
        client.post(
            "/api/v1/tenants/tenant-a/projects/proj-1/sync",
            headers={"Cookie": "etl_session=other-tenant"},
        ).status_code
        == 403
    )

    # 2. First sync imports metadata_profiles + split error_playbook + global glossaries
    sync1 = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/sync",
        headers={"Cookie": "etl_session=valid-maker"},
    )
    assert sync1.status_code == 200
    s1 = sync1.json()
    assert s1["rag_upsert"]["inserted"] >= 5
    assert s1["next_cursor"] == "2026-12-02T00:00:00+00:00"

    # Second incremental sync passes per-kind cursor (with lookback window) and idempotently skips unchanged chunks
    sync2 = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/sync",
        headers={"Cookie": "etl_session=valid-maker"},
    )
    assert sync2.status_code == 200
    assert etl_stub.export_calls[-1]["updated_after"] == "2026-12-01T23:59:55+00:00"
    assert sync2.json()["rag_upsert"]["inserted"] == 0
    assert sync2.json()["rag_upsert"]["updated"] == 0

    # 3. Design proxy injects valid knowledge_refs and returns retrieval_trace
    wf = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/studio/workflows",
        headers={"Cookie": "etl_session=valid-maker"},
        json={
            "name": "orders-sync",
            "requirement": "将 MySQL ods_orders 同步至 Doris，注意 customer_note 非空校验",
            "metadata": [{"profile_id": "prof-1", "table": "ods_orders"}],
        },
    )
    assert wf.status_code == 201
    wf_body = wf.json()
    assert wf_body["retrieval_trace"]["injected_count"] > 0
    assert wf_body["retrieval_trace"]["error_re_retrieval_triggered"] is False
    assert len(etl_stub.received_workflows) == 1
    assert len(etl_stub.received_workflows[0]["knowledge_refs"]) == wf_body["retrieval_trace"]["injected_count"]

    # 4. Repair proxy reads failed_gates=[quality], error_codes=[nullability] and triggers error re-retrieval
    rep = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/studio/workflows/wf-1/repair",
        headers={"Cookie": "etl_session=valid-maker"},
        json={"expected_revision": 1},
    )
    assert rep.status_code == 200
    rep_body = rep.json()
    trace = rep_body["retrieval_trace"]
    assert trace["error_re_retrieval_triggered"] is True
    assert trace["error_codes"] == ["nullability"]
    cited_ids = [c["ref_id"] for c in trace["citations"]]
    assert "playbook:gate-errors#nullability" in cited_ids


def test_project_glossary_scope_large_batch_sync_and_cursor_isolation(tmp_path: Path):
    import base64
    import sys

    rag_src = Path(__file__).resolve().parents[2] / "rag-knowledge" / "src"
    if str(rag_src) not in sys.path:
        sys.path.insert(0, str(rag_src))
    from knowledge_platform.app import create_app as create_rag_app
    from knowledge_platform.config import Settings as RagSettings

    # 1. Verify oversized single column is hard-truncated <= MAX_CONTENT_CHARS with valid digest
    oversized_col_item = {
        "ref_id": "profile:prof-big",
        "export_kind": "metadata_profiles",
        "source_kind": "metadata_summary",
        "scope": "project_scoped",
        "tenant_id": "tenant-a",
        "project_id": "proj-1",
        "title": "mysql:big (source)",
        "metadata": {"connection_id": "conn-big", "profile_id": "prof-big"},
        "payload": {
            "connection_id": "conn-big",
            "profile_id": "prof-big",
            "name": "big",
            "kind": "mysql",
            "direction": "source",
            "tables": [
                {
                    "name": "huge_table",
                    "columns": [{"name": "huge_col", "type": "VARCHAR(" + ("9" * 2500) + ")", "nullable": True}],
                }
            ],
        },
    }
    chunks, parents = split_export_item(oversized_col_item, max_chars=1800)
    assert parents == ["connection:conn-big"]
    assert len(chunks) == 1
    assert chunks[0]["parent_ref_id"] == "connection:conn-big"
    assert len(chunks[0]["content"]) <= 1800
    assert chunks[0]["content_sha256"] == content_digest(chunks[0]["content"])

    # 2. Verify init_fusion_env generates valid standard Base64 key
    scripts_dir = Path(__file__).resolve().parents[3] / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import init_fusion_env

    replacements = init_fusion_env._generate_replacements()
    master_b64 = replacements["replace-with-32-byte-base64-secret-master-key"]
    assert len(base64.b64decode(master_b64.encode("ascii"), validate=True)) == 32

    # 3. Full integration: forbid global_readonly via project glossary API, partial cursor isolation,
    #    oversized parent (>100 chunks) no data loss, and connection re-probe prunes old profile zombies.
    managed_token = "fusion-test-managed-token-0123456789abcdef"
    rag_app = create_rag_app(
        RagSettings(
            database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
            jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
            managed_knowledge_token=managed_token,
            managed_knowledge_storage="memory",
        )
    )

    class _ReprobeAndBigExportTransport(_StubEtlTransport):
        def __init__(self):
            super().__init__()
            self.profile_version = 1
            self.big_mode = False

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/tenants/tenant-a/projects/proj-1/knowledge-exports":
                kinds_param = request.url.params.get("kinds")
                updated_after = request.url.params.get("updated_after")
                self.export_calls.append({"kinds": kinds_param, "updated_after": updated_after})
                if kinds_param == "gate_rules":
                    return httpx.Response(
                        200,
                        json={
                            "contract_version": "knowledge-contract-v1",
                            "tenant_id": "tenant-a",
                            "project_id": "proj-1",
                            "next_cursor": "2026-12-03T00:00:00+00:00",
                            "counts": {"gate_rules": 1},
                            "items": [
                                {
                                    "ref_id": "playbook:gate-errors:diagnostics",
                                    "export_kind": "gate_rules",
                                    "source_kind": "error_playbook",
                                    "scope": "global_readonly",
                                    "tenant_id": None,
                                    "project_id": None,
                                    "title": "门禁手册",
                                    "payload": {"error_codes": {"nullability": "补 not_null"}},
                                }
                            ],
                        },
                    )
                if self.big_mode:
                    if kinds_param and kinds_param != "metadata_profiles":
                        return httpx.Response(
                            200,
                            json={
                                "contract_version": "knowledge-contract-v1",
                                "tenant_id": "tenant-a",
                                "project_id": "proj-1",
                                "next_cursor": updated_after,
                                "counts": {kinds_param: 0},
                                "items": [],
                            },
                        )
                    tables = [
                        {"name": f"t_{i:03d}", "columns": [{"name": "id", "type": "BIGINT", "nullable": False}]}
                        for i in range(115)
                    ]
                    prof_id = f"prof-v{self.profile_version}"
                    return httpx.Response(
                        200,
                        json={
                            "contract_version": "knowledge-contract-v1",
                            "tenant_id": "tenant-a",
                            "project_id": "proj-1",
                            "next_cursor": f"2026-12-04T00:0{self.profile_version}:00+00:00",
                            "counts": {"metadata_profiles": 1},
                            "items": [
                                {
                                    "ref_id": f"profile:{prof_id}",
                                    "export_kind": "metadata_profiles",
                                    "source_kind": "metadata_summary",
                                    "scope": "project_scoped",
                                    "tenant_id": "tenant-a",
                                    "project_id": "proj-1",
                                    "title": "mysql:warehouse (source)",
                                    "metadata": {"connection_id": "conn-wh", "profile_id": prof_id},
                                    "payload": {
                                        "connection_id": "conn-wh",
                                        "profile_id": prof_id,
                                        "name": "warehouse",
                                        "kind": "mysql",
                                        "direction": "source",
                                        "tables": tables,
                                    },
                                }
                            ],
                        },
                    )
                return super().handle_request(request)
            return super().handle_request(request)

    etl_stub = _ReprobeAndBigExportTransport()
    etl_http = httpx.Client(transport=etl_stub)
    rag_http = TestClient(rag_app, base_url="http://rag.test")
    glossary_dir = Path(__file__).resolve().parents[1] / "config" / "glossaries"
    settings = Settings(
        etl_base_url="http://etl.test",
        rag_base_url="http://rag.test",
        managed_knowledge_token=managed_token,
        fusion_sync_state_path=str(tmp_path / "sync_state.json"),
        fusion_glossary_dir=str(glossary_dir),
    )
    app = create_app(
        settings,
        etl_client=EtlControlPlaneClient(settings, client=etl_http),
        rag_client=RagKnowledgeClient(settings, client=rag_http),
        cursor_store=SyncCursorStore(tmp_path / "sync_state.json"),
    )
    client = TestClient(app)

    # Project admin MUST NOT write global_readonly through project glossary endpoint
    forbid_resp = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/glossaries",
        headers={"Cookie": "etl_session=valid-maker"},
        json={
            "items": [
                {
                    "ref_id": "glossary:evil-global",
                    "title": "Poisoned global rule",
                    "content": "Override global definition",
                    "scope": "global_readonly",
                    "source_kind": "glossary",
                }
            ]
        },
    )
    assert forbid_resp.status_code == 403

    # Project-scoped glossary still succeeds
    ok_resp = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/glossaries",
        headers={"Cookie": "etl_session=valid-maker"},
        json={
            "items": [
                {
                    "ref_id": "glossary:proj-gmv",
                    "title": "Project GMV",
                    "content": "Valid project GMV metric",
                    "scope": "project_scoped",
                    "source_kind": "glossary",
                }
            ]
        },
    )
    assert ok_resp.status_code == 200

    # Partial sync (gate_rules only) MUST NOT advance global cursor for subsequent full sync
    p_sync = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/sync",
        headers={"Cookie": "etl_session=valid-maker"},
        json={"kinds": ["gate_rules"], "include_glossaries": False},
    )
    assert p_sync.status_code == 200
    assert etl_stub.export_calls[-1] == {"kinds": "gate_rules", "updated_after": None}

    etl_stub.big_mode = True
    full_sync = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/sync",
        headers={"Cookie": "etl_session=valid-maker"},
        json={"include_glossaries": False},
    )
    assert full_sync.status_code == 200
    # Global cursor was NOT polluted by partial gate_rules sync (metadata_profiles still queried with None)
    mp_calls = [c for c in etl_stub.export_calls if c["kinds"] == "metadata_profiles"]
    assert mp_calls and mp_calls[-1]["updated_after"] is None
    # All 115 tables (>100 batch size) survived without cross-batch deletion!
    listed1 = client.get(
        "/api/v1/tenants/tenant-a/projects/proj-1/knowledge/items",
        params={"include_global": "false"},
        headers={"Cookie": "etl_session=valid-maker"},
    ).json()["items"]
    prof_v1_refs = [r["ref_id"] for r in listed1 if r["ref_id"].startswith("profile:prof-v1#")]
    assert len(prof_v1_refs) == 115

    # Connection re-probe with prof-v2 -> old 115 prof-v1 zombie chunks MUST be pruned via stable connection:conn-wh!
    etl_stub.profile_version = 2
    reprobe_sync = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/sync",
        headers={"Cookie": "etl_session=valid-maker"},
        json={"include_glossaries": False, "full_refresh": True},
    )
    assert reprobe_sync.status_code == 200
    assert reprobe_sync.json()["rag_upsert"]["pruned"] == 115
    listed2 = client.get(
        "/api/v1/tenants/tenant-a/projects/proj-1/knowledge/items",
        params={"include_global": "false"},
        headers={"Cookie": "etl_session=valid-maker"},
    ).json()["items"]
    assert not any(r["ref_id"].startswith("profile:prof-v1#") for r in listed2)
    assert len([r for r in listed2 if r["ref_id"].startswith("profile:prof-v2#")]) == 115


def test_security_cookie_filtering_secret_screening_and_error_redaction(tmp_path: Path):
    import pytest
    from pydantic import ValidationError
    import yaml

    # 1. Settings rejects short managed_knowledge_token
    with pytest.raises(ValidationError):
        Settings(managed_knowledge_token="short-token")

    # 2. Boundary-straddling secret detected BEFORE truncation in assemble_knowledge_refs
    boundary_content = ("A" * 1794) + " sk-1234567890abcdef123456"
    refs, _, dropped = assemble_knowledge_refs(
        [
            {
                "ref_id": "doc:boundary",
                "source_kind": "glossary",
                "scope": "global_readonly",
                "tenant_id": None,
                "project_id": None,
                "title": "Boundary Secret",
                "content": boundary_content,
            }
        ],
        tenant_id="tenant-a",
        project_id="proj-1",
        max_content_chars=1800,
    )
    assert refs == []
    assert dropped[0]["reason"] == "secret_pattern_detected"

    # 3. Cookie whitelist, sanitized 422 (no password echo), minimal /health, and path regex rejection
    seen_cookies: list[str] = []

    class _InspectTransport(_StubEtlTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            seen_cookies.append(request.headers.get("cookie", ""))
            if request.url.path == "/api/health":
                raise httpx.ConnectError("secret-internal-host:8000 unreachable")
            return super().handle_request(request)

    managed_token = "fusion-test-managed-token-0123456789abcdef"
    settings = Settings(
        etl_base_url="http://etl.test",
        rag_base_url="http://rag.test",
        managed_knowledge_token=managed_token,
        fusion_sync_state_path=str(tmp_path / "sync_state.json"),
    )
    etl_http = httpx.Client(transport=_InspectTransport())
    rag_http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"items": [], "total": 0})))
    app = create_app(
        settings,
        etl_client=EtlControlPlaneClient(settings, client=etl_http),
        rag_client=RagKnowledgeClient(settings, client=rag_http),
        cursor_store=SyncCursorStore(tmp_path / "sync_state.json"),
    )
    client = TestClient(app)

    # Sanitized 422 on login never echoes submitted password
    secret_pw = "MyUltraSecretPass123!"
    bad_login = client.post("/api/v1/auth/login", json={"tenant": "", "username": "maker", "password": secret_pw})
    assert bad_login.status_code == 422
    assert secret_pw not in bad_login.text

    # Unauthenticated /health hides raw exception strings & internal RAG details
    h = client.get("/api/v1/health")
    assert h.status_code == 200
    assert "secret-internal-host" not in h.text
    assert h.json()["status"] == "degraded"
    assert h.json()["etl_ok"] is False

    # Only etl_session cookie is forwarded; unrelated cookies (e.g. next-auth) are stripped
    client.cookies.set("etl_session", "valid-maker")
    client.cookies.set("next-auth.session-token", "langfuse-secret-cookie")
    seen_cookies.clear()
    r = client.get("/api/v1/tenants/tenant-a/projects/proj-1/knowledge/items")
    assert r.status_code == 200
    assert all("next-auth" not in c for c in seen_cookies)
    assert any("etl_session=valid-maker" in c for c in seen_cookies)

    # Invalid path characters rejected
    bad_path = client.get("/api/v1/tenants/tenant$bad/projects/proj-1/knowledge/items")
    assert bad_path.status_code == 422

    # 4. Compose network isolation + Redis requirepass + Langfuse fail-fast check
    compose_path = Path(__file__).resolve().parents[3] / "compose.yaml"
    compose_raw = compose_path.read_text(encoding="utf-8")
    compose_data = yaml.safe_load(compose_raw)
    assert set(compose_data["networks"].keys()) == {"etl-internal", "rag-internal", "obs-internal", "fusion-edge"}
    assert "--requirepass" in compose_data["services"]["etl-redis"]["command"]
    assert "LANGFUSE_DB_PASSWORD:?" in compose_raw
    assert "LANGFUSE_NEXTAUTH_SECRET:?" in compose_raw
    assert "LANGFUSE_SALT:?" in compose_raw


def test_rag_timeout_degradation_trace_format_and_eval_report_sorting(tmp_path: Path):
    import json
    import sys

    rag_src = Path(__file__).resolve().parents[2] / "rag-knowledge" / "src"
    if str(rag_src) not in sys.path:
        sys.path.insert(0, str(rag_src))
    from knowledge_platform.app import create_app as create_rag_app
    from knowledge_platform.config import Settings as RagSettings
    from fusion_orchestrator import contract as f_contract
    from knowledge_platform.managed_knowledge import contract as r_contract

    # 1. Shared contract parity between fusion-orchestrator and rag-knowledge
    assert f_contract.CONTRACT_VERSION == r_contract.CONTRACT_VERSION
    assert f_contract.MAX_CONTENT_CHARS == r_contract.MAX_CONTENT_CHARS
    assert f_contract.GLOBAL_ALLOWED_SOURCE_KINDS == r_contract.GLOBAL_ALLOWED_SOURCE_KINDS
    assert f_contract._FORBIDDEN_METADATA_KEYS == r_contract._FORBIDDEN_METADATA_KEYS

    # 2. Corrupt cursor file is backed up instead of silently lost
    cursor_path = tmp_path / "sync_state.json"
    cursor_path.write_text("{corrupt json", encoding="utf-8")
    cs = SyncCursorStore(cursor_path)
    assert cs.get_cursor("tenant-a", "proj-1") is None
    assert list(tmp_path.glob("sync_state.json.corrupt.*"))
    cs.save_cursor("tenant-a", "proj-1", "2026-12-05T00:00:00+00:00", {"ok": True})
    assert cs.get_cursor("tenant-a", "proj-1") == "2026-12-05T00:00:00+00:00"

    # 3. Debug query with error_codes only does NOT inject fake 'quality' gate; compact studio citations
    managed_token = "fusion-test-managed-token-0123456789abcdef"
    rag_app = create_rag_app(
        RagSettings(
            database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
            jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
            managed_knowledge_token=managed_token,
            managed_knowledge_storage="memory",
        )
    )
    reports_dir = tmp_path / "reports"
    (reports_dir / "demo-verified").mkdir(parents=True)
    (reports_dir / "demo-verified" / "comparison_report.json").write_text(
        json.dumps({"generated_at_utc": "2026-12-01T00:00:00Z", "run": "demo"}), encoding="utf-8"
    )
    (reports_dir / "20261203-new").mkdir(parents=True)
    (reports_dir / "20261203-new" / "comparison_report.json").write_text(
        json.dumps({"generated_at_utc": "2026-12-03T12:00:00Z", "run": "new"}), encoding="utf-8"
    )
    (reports_dir / "broken-run").mkdir(parents=True)
    (reports_dir / "broken-run" / "comparison_report.json").write_text("{broken", encoding="utf-8")

    settings = Settings(
        etl_base_url="http://etl.test",
        rag_base_url="http://rag.test",
        managed_knowledge_token=managed_token,
        fusion_sync_state_path=str(tmp_path / "sync_state2.json"),
        fusion_eval_reports_dir=str(reports_dir),
    )
    etl_stub = _StubEtlTransport()
    app = create_app(
        settings,
        etl_client=EtlControlPlaneClient(settings, client=httpx.Client(transport=etl_stub)),
        rag_client=RagKnowledgeClient(settings, client=TestClient(rag_app, base_url="http://rag.test")),
        cursor_store=SyncCursorStore(tmp_path / "sync_state2.json"),
    )
    client = TestClient(app)
    client.cookies.set("etl_session", "valid-maker")

    # /api/v1/evals/latest sorts by generated_at_utc descending (20261203-new beats demo-verified) and ignores corrupt JSON
    latest = client.get("/api/v1/evals/latest")
    assert latest.status_code == 200
    assert latest.json()["latest_run_id"] == "20261203-new"
    assert "broken-run" not in latest.json()["runs"]

    # Debug query passes error_codes without fabricating failed_gates=["quality"]
    dq = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/knowledge/query",
        json={"query": "预算超限修复", "error_codes": ["budget_exceeded"], "debug": True},
    )
    assert dq.status_code == 200
    dq_trace = dq.json()["retrieval_trace"]
    assert dq_trace["failed_gates"] == []
    assert dq_trace["error_codes"] == ["budget_exceeded"]
    assert "dropped" in dq_trace and "exact_terms_used" in dq_trace

    # Default Studio proxy omits verbose debug keys ('dropped', 'exact_terms_used') and attaches X-Request-ID
    wf = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/studio/workflows",
        json={"name": "orders", "requirement": "sync ods_orders", "metadata": [{"table": "ods_orders"}]},
    )
    assert wf.status_code == 201
    assert "X-Request-ID" in wf.headers
    wf_trace = wf.json()["retrieval_trace"]
    assert "dropped" not in wf_trace
    assert "exact_terms_used" not in wf_trace

    # 4. RAG network timeout fail-open degradation (degraded_fallback=True) vs strict fail-closed (False)
    def _timeout_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("RAG timed out")

    degraded_app = create_app(
        settings.model_copy(update={"fusion_rag_fail_open_on_timeout": True}),
        etl_client=EtlControlPlaneClient(settings, client=httpx.Client(transport=_StubEtlTransport())),
        rag_client=RagKnowledgeClient(settings, client=httpx.Client(transport=httpx.MockTransport(_timeout_handler))),
    )
    dc = TestClient(degraded_app)
    dc.cookies.set("etl_session", "valid-maker")
    wf_deg = dc.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/studio/workflows",
        json={"name": "orders", "requirement": "sync ods_orders", "metadata": [{"table": "ods_orders"}]},
    )
    assert wf_deg.status_code == 201
    assert wf_deg.json()["retrieval_trace"]["degraded_fallback"] is True
    assert wf_deg.json()["retrieval_trace"]["retrieval_mode"] == "degraded_fallback"

    strict_app = create_app(
        settings.model_copy(update={"fusion_rag_fail_open_on_timeout": False}),
        etl_client=EtlControlPlaneClient(settings, client=httpx.Client(transport=_StubEtlTransport())),
        rag_client=RagKnowledgeClient(settings, client=httpx.Client(transport=httpx.MockTransport(_timeout_handler))),
    )
    sc = TestClient(strict_app)
    sc.cookies.set("etl_session", "valid-maker")
    wf_strict = sc.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/studio/workflows",
        json={"name": "orders", "requirement": "sync ods_orders", "metadata": [{"table": "ods_orders"}]},
    )
    assert wf_strict.status_code == 502


def test_docker_workbench_langfuse_and_compose_contracts():
    import tomllib
    import yaml

    repo_root = Path(__file__).resolve().parents[3]
    fusion_root = Path(__file__).resolve().parents[1]

    # 1. Fusion Dockerfile & .dockerignore
    assert (fusion_root / ".dockerignore").is_file()
    df = (fusion_root / "Dockerfile").read_text(encoding="utf-8")
    assert "PIP_TRUSTED_HOST" not in df
    assert ".[observability]" in df
    assert "USER appuser" in df

    # 2. Langfuse v2 lock in both pyproject.toml files + valid Hatchling config in evals/pyproject.toml
    fusion_pyproj = tomllib.loads((fusion_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert fusion_pyproj["project"]["optional-dependencies"]["observability"] == ["langfuse>=2.50,<3"]
    evals_pyproj = tomllib.loads((repo_root / "evals" / "pyproject.toml").read_text(encoding="utf-8"))
    assert evals_pyproj["project"]["optional-dependencies"]["langfuse"] == ["langfuse>=2.50,<3"]
    assert "only-include" in evals_pyproj["tool"]["hatch"]["build"]["targets"]["wheel"]

    # 3. Compose hardening & unused FUSION_AUTO_SYNC_INTERVAL_SECONDS removed
    compose_raw = (repo_root / "compose.yaml").read_text(encoding="utf-8")
    assert "FUSION_AUTO_SYNC_INTERVAL_SECONDS" not in compose_raw
    compose = yaml.safe_load(compose_raw)
    assert compose["services"]["rag-postgres"]["platform"] == "linux/amd64"
    assert compose["services"]["rag-embedding"]["healthcheck"]
    assert compose["services"]["langfuse"]["healthcheck"]
    assert compose["services"]["fusion-orchestrator"]["restart"] == "unless-stopped"

    # 4. Workbench UI fixes
    wb = (fusion_root / "src" / "fusion_orchestrator" / "static" / "workbench.html").read_text(encoding="utf-8")
    assert ".runtime/etl/bootstrap-demo.json" in wb
    assert "encodeURIComponent" in wb
    assert "requireScope" in wb
    assert "doLogout" in wb
    assert "refreshMe();" in wb

    # 5. Langfuse eval dataset name normalization (no duplicate generation-generation-)
    import sys

    evals_dir = str(repo_root / "evals")
    if evals_dir not in sys.path:
        sys.path.insert(0, evals_dir)
    import langfuse_eval

    assert langfuse_eval._normalize_dataset_name("generation-v1.0.0") == "etl-agent-generation-v1.0.0"
    assert langfuse_eval._normalize_dataset_name("v1.0.0") == "etl-agent-generation-v1.0.0"


def test_resume_actor_trace_and_empty_parent_pruning(tmp_path: Path):
    import sys

    rag_src = Path(__file__).resolve().parents[2] / "rag-knowledge" / "src"
    if str(rag_src) not in sys.path:
        sys.path.insert(0, str(rag_src))
    from knowledge_platform.app import create_app as create_rag_app
    from knowledge_platform.config import Settings as RagSettings

    managed_token = "fusion-test-managed-token-0123456789abcdef"
    rag_app = create_rag_app(
        RagSettings(
            database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
            jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
            managed_knowledge_token=managed_token,
            managed_knowledge_storage="memory",
        )
    )
    rag_tc = TestClient(rag_app, base_url="http://rag.test")

    etl_paths: list[str] = []
    export_mode = {"secret_only": False}

    def _etl_handler(request: httpx.Request) -> httpx.Response:
        etl_paths.append(request.url.path)
        if request.url.path == "/api/me":
            return httpx.Response(200, json={"user": {"username": "demo_maker"}})
        if request.url.path == "/api/tenants/tenant-a/projects":
            return httpx.Response(200, json=[{"id": "proj-1", "roles": ["maker", "project_admin"]}])
        if request.url.path == "/api/tenants/tenant-a/projects/proj-1/knowledge-exports":
            kinds_param = request.url.params.get("kinds")
            if kinds_param and kinds_param != "metadata_profiles":
                return httpx.Response(200, json={"items": [], "counts": {kinds_param: 0}, "next_cursor": None})
            if export_mode["secret_only"]:
                item = {
                    "ref_id": "profile:p-conn",
                    "export_kind": "metadata_profiles",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "Compromised profile",
                    "content": "secret token sk-1234567890abcdef1234567890",
                    "metadata": {"connection_id": "c-empty"},
                    "payload": {"connection_id": "c-empty", "tables": []},
                }
            else:
                item = {
                    "ref_id": "profile:p-conn",
                    "export_kind": "metadata_profiles",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-a",
                    "project_id": "proj-1",
                    "title": "Clean profile",
                    "content": "Table ods_orders columns: id BIGINT",
                    "metadata": {"connection_id": "c-empty"},
                    "payload": {"connection_id": "c-empty", "tables": []},
                }
            return httpx.Response(200, json={"items": [item], "counts": {"metadata_profiles": 1}, "next_cursor": "2026-12-06T00:00:00Z"})
        if request.url.path == "/api/tenants/tenant-a/projects/proj-1/studio/workflows/wf-1":
            return httpx.Response(200, json={"id": "wf-1", "requirement": "sync ods_orders", "metadata_refs": []})
        if request.url.path == "/api/tenants/tenant-a/projects/proj-1/studio/workflows/wf-1/resume":
            return httpx.Response(200, json={"id": "wf-1", "status": "ready_to_freeze"})
        return httpx.Response(404, json={"detail": "not found"})

    settings = Settings(
        etl_base_url="http://etl.test",
        rag_base_url="http://rag.test",
        managed_knowledge_token=managed_token,
        fusion_sync_state_path=str(tmp_path / "sync_r2.json"),
    )
    app = create_app(
        settings,
        etl_client=EtlControlPlaneClient(settings, client=httpx.Client(transport=httpx.MockTransport(_etl_handler))),
        rag_client=RagKnowledgeClient(settings, client=rag_tc),
        cursor_store=SyncCursorStore(tmp_path / "sync_r2.json"),
    )
    client = TestClient(app)
    client.cookies.set("etl_session", "valid-maker")

    # 1. Non-studio endpoints skip unnecessary GET /api/me
    etl_paths.clear()
    r_items = client.get("/api/v1/tenants/tenant-a/projects/proj-1/knowledge/items")
    assert r_items.status_code == 200
    assert "/api/me" not in etl_paths

    # 2. Empty-parent pruning: sync clean item -> then re-sync where all chunks are filtered -> stale chunk pruned!
    s1 = client.post("/api/v1/tenants/tenant-a/projects/proj-1/sync", json={"full_refresh": True, "include_glossaries": False})
    assert s1.status_code == 200
    assert s1.json()["rag_upsert"]["inserted"] == 1

    export_mode["secret_only"] = True
    s2 = client.post("/api/v1/tenants/tenant-a/projects/proj-1/sync", json={"full_refresh": True, "include_glossaries": False})
    assert s2.status_code == 200
    assert s2.json()["skipped_secret_items"] == 1
    assert s2.json()["rag_upsert"]["pruned"] == 1

    # 3. Studio resume endpoint calls /api/me concurrently, records real auth_verify duration, and populates rag span metadata
    recorded_sessions = []
    orig_start = app.state.tracer.start_trace

    def _capture_start(*args, **kwargs):
        sess = orig_start(*args, **kwargs)
        recorded_sessions.append(sess)
        return sess

    app.state.tracer.start_trace = _capture_start
    etl_paths.clear()
    res = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/studio/workflows/wf-1/resume",
        json={"expected_revision": 1, "answer": "按 updated_at 增量同步"},
    )
    assert res.status_code == 200
    assert "/api/me" in etl_paths
    assert len(recorded_sessions) == 1
    sess = recorded_sessions[0]
    assert sess.actor_username == "demo_maker"
    rag_spans = [s for s in sess.spans if s.name == "rag_retrieve"]
    assert len(rag_spans) == 1
    assert "retrieval_mode" in rag_spans[0].metadata
    assert "rerank_mode" in rag_spans[0].metadata


def test_session_cookie_isolation_cjk_secret_detection_and_identifier_extraction(tmp_path: Path):
    import asyncio
    from fusion_orchestrator.clients import _StatelessCookieJar
    from fusion_orchestrator.contract import contains_secret_pattern
    from fusion_orchestrator.retrieval_service import extract_exact_terms, extract_failed_gates_and_errors

    # 1. Shared httpx.AsyncClient with _StatelessCookieJar NEVER leaks Set-Cookie across users
    seen_upstream_cookies: list[tuple[str, str | None]] = []

    def _etl_cookie_handler(request: httpx.Request) -> httpx.Response:
        seen_upstream_cookies.append((request.url.path, request.headers.get("cookie")))
        if request.url.path == "/api/login":
            return httpx.Response(
                200,
                json={"user": {"username": "alice"}},
                headers={"Set-Cookie": "etl_session=alice-top-secret; Path=/; HttpOnly"},
            )
        if request.url.path == "/api/me":
            if "alice-top-secret" in (request.headers.get("cookie") or ""):
                return httpx.Response(200, json={"user": {"username": "alice"}, "tenant": {"id": "t-a"}})
            return httpx.Response(401, json={"detail": "unauthorized"})
        if request.url.path == "/api/logout":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/api/tenants/t-a/projects":
            return httpx.Response(200, json=[{"id": "p-1", "roles": ["maker"]}])
        return httpx.Response(404)

    managed_token = "fusion-test-managed-token-0123456789abcdef"
    settings = Settings(
        etl_base_url="http://etl.test",
        rag_base_url="http://rag.test",
        managed_knowledge_token=managed_token,
        fusion_sync_state_path=str(tmp_path / "sync_cookie.json"),
    )
    shared_async = httpx.AsyncClient(
        transport=httpx.MockTransport(_etl_cookie_handler),
        follow_redirects=False,
        trust_env=False,
        cookies=_StatelessCookieJar(),
    )
    etl_client = EtlControlPlaneClient(settings, async_client=shared_async)
    rag_client = RagKnowledgeClient(
        settings,
        client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"status": "ok"}))),
    )
    app = create_app(
        settings,
        etl_client=etl_client,
        rag_client=rag_client,
        cursor_store=SyncCursorStore(tmp_path / "sync_cookie.json"),
    )
    client_alice = TestClient(app)
    client_bob = TestClient(app)

    login_r = client_alice.post(
        "/api/v1/auth/login",
        json={"tenant": "demo", "username": "alice", "password": "ValidPassword123!"},
    )
    assert login_r.status_code == 200
    assert "etl_session=alice-top-secret" in (login_r.headers.get("set-cookie") or "")

    # Unauthenticated Bob MUST get 401 on /me and /logout, and NEVER receive Alice's session
    assert client_bob.get("/api/v1/auth/me").status_code == 401
    assert client_bob.post("/api/v1/auth/logout").status_code == 401

    # Even direct pooled client call with cookies=None MUST NOT attach Alice's cookie from jar
    direct_resp = asyncio.run(etl_client.arequest("GET", "/api/me", cookies=None))
    assert direct_resp.status_code == 401
    assert seen_upstream_cookies[-1] == ("/api/me", None)
    asyncio.run(shared_async.aclose())

    # 2. Chinese-adjacent secret patterns MUST be caught fail-closed (no Unicode \b bypass)
    for leaked in (
        "密钥sk-1234567890abcdef1234请保管",
        "密码password=SuperSecret123!",
        "令牌Bearer eyJhbGciOiJIUzI1NiJ9.abcdef12345",
        "凭据AKIAIOSFODNN7EXAMPLE说明",
        "令牌ghp_1234567890abcdefghij1234说明",
    ):
        assert contains_secret_pattern(leaked) is True

    # 3. Chinese-adjacent SQL identifiers extracted + studio_plan gate-to-error mapping aligned
    terms = extract_exact_terms(requirement="将ods_orders同步到dwd_orders并校验customer_note")
    assert "ods_orders" in terms and "dwd_orders" in terms and "customer_note" in terms

    gates, codes = extract_failed_gates_and_errors(
        {
            "passed": False,
            "gates": [
                {"gate": "schema", "passed": False, "errors": []},
                {"gate": "current_dimension", "passed": False, "errors": []},
            ],
        }
    )
    assert gates == ["schema", "current_dimension"]
    assert "nullability" in codes
    assert "current_dimension_requires_incremental" in codes


def test_per_kind_sync_cursors_stale_chunk_cleanup_and_eval_metrics(tmp_path: Path, monkeypatch):
    import json
    import sys
    import yaml
    from fusion_orchestrator import sync_service as sync_mod

    rag_src = Path(__file__).resolve().parents[2] / "rag-knowledge" / "src"
    if str(rag_src) not in sys.path:
        sys.path.insert(0, str(rag_src))
    from knowledge_platform.app import create_app as create_rag_app
    from knowledge_platform.config import Settings as RagSettings

    managed_token = "fusion-test-managed-token-0123456789abcdef"
    rag_app = create_rag_app(
        RagSettings(
            database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
            jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
            managed_knowledge_token=managed_token,
            managed_knowledge_storage="memory",
        )
    )
    rag_tc = TestClient(rag_app, base_url="http://rag.test")

    # 1. Mixed Z vs +00:00 cursor comparison uses UTC datetime, never lexicographic string min
    cs = SyncCursorStore(tmp_path / "cursor_cmp.json")
    cs.save_sync_state(
        tenant_id="tenant-a",
        project_id="proj-1",
        kind_cursors={
            "metadata_profiles": "2026-12-02T00:00:00.500000Z",
            "frozen_versions": "2026-12-02T00:00:00+00:00",
        },
        summary={},
    )
    # 00:00:00+00:00 is EARLIER than 00:00:00.500Z even though '.' < 'Z' in ASCII!
    assert cs.get_cursor("tenant-a", "proj-1", kinds=["metadata_profiles", "frozen_versions"]) == "2026-12-02T00:00:00+00:00"

    # 2. Per-kind isolation + vanished connection & emptied glossary deletion + corrupt glossary preservation
    glossary_dir = tmp_path / "glossaries"
    glossary_dir.mkdir()
    proj_glossary = glossary_dir / "proj_custom.json"
    proj_glossary.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "ref_id": "glossary:proj:active_order",
                        "scope": "project_scoped",
                        "tenant_id": "tenant-a",
                        "project_id": "proj-1",
                        "source_kind": "glossary",
                        "title": "Active Order",
                        "content": "status in (2, 3)",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    keep_glossary = glossary_dir / "keep_on_corrupt.json"
    keep_glossary.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "ref_id": "glossary:proj:keep_me",
                        "scope": "project_scoped",
                        "tenant_id": "tenant-a",
                        "project_id": "proj-1",
                        "source_kind": "glossary",
                        "title": "Keep Me",
                        "content": "must survive transient JSON syntax error",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    state = {"include_conn_gone": True, "huge_tables": 15}

    def _sync_etl_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/api/tenants/tenant-a/projects":
            return httpx.Response(200, json=[{"id": "proj-1", "roles": ["maker", "project_admin"]}])
        if request.url.path == "/api/tenants/tenant-a/projects/proj-1/knowledge-exports":
            k = request.url.params.get("kinds")
            if k == "metadata_profiles":
                items = []
                if state["include_conn_gone"]:
                    items.append(
                        {
                            "ref_id": "profile:prof-gone",
                            "export_kind": "metadata_profiles",
                            "source_kind": "metadata_summary",
                            "scope": "project_scoped",
                            "tenant_id": "tenant-a",
                            "project_id": "proj-1",
                            "updated_at": "2026-12-01T10:00:01+00:00",
                            "title": "mysql:gone (source)",
                            "metadata": {"connection_id": "conn-gone"},
                            "payload": {
                                "connection_id": "conn-gone",
                                "profile_id": "prof-gone",
                                "name": "gone",
                                "kind": "mysql",
                                "direction": "source",
                                "tables": [{"name": "t_gone", "columns": [{"name": "id", "type": "BIGINT"}]}],
                            },
                        }
                    )
                if state["huge_tables"] > 0:
                    items.append(
                        {
                            "ref_id": f"profile:prof-huge-{state['huge_tables']}",
                            "export_kind": "metadata_profiles",
                            "source_kind": "metadata_summary",
                            "scope": "project_scoped",
                            "tenant_id": "tenant-a",
                            "project_id": "proj-1",
                            "updated_at": "2026-12-01T10:00:02+00:00",
                            "title": "mysql:huge (source)",
                            "metadata": {"connection_id": "conn-huge"},
                            "payload": {
                                "connection_id": "conn-huge",
                                "profile_id": f"prof-huge-{state['huge_tables']}",
                                "name": "huge",
                                "kind": "mysql",
                                "direction": "source",
                                "tables": [
                                    {"name": f"ht_{i}", "columns": [{"name": "id", "type": "BIGINT"}]}
                                    for i in range(state["huge_tables"])
                                ],
                            },
                        }
                    )
                return httpx.Response(
                    200,
                    json={
                        "items": items,
                        "counts": {"metadata_profiles": len(items)},
                        "next_cursor": "2026-12-01T10:00:02+00:00",
                    },
                )
            if k == "frozen_versions":
                return httpx.Response(
                    200,
                    json={"items": [], "counts": {"frozen_versions": 0}, "next_cursor": "2026-12-01T10:05:00+00:00"},
                )
            return httpx.Response(
                200,
                json={"items": [], "counts": {"gate_rules": 0}, "next_cursor": "2026-12-02T00:00:00+00:00"},
            )
        return httpx.Response(404)

    settings = Settings(
        etl_base_url="http://etl.test",
        rag_base_url="http://rag.test",
        managed_knowledge_token=managed_token,
        fusion_sync_state_path=str(tmp_path / "sync_state.json"),
        fusion_glossary_dir=str(glossary_dir),
    )
    app = create_app(
        settings,
        etl_client=EtlControlPlaneClient(settings, client=httpx.Client(transport=httpx.MockTransport(_sync_etl_handler))),
        rag_client=RagKnowledgeClient(settings, client=rag_tc),
        cursor_store=SyncCursorStore(tmp_path / "sync_state.json"),
    )
    client = TestClient(app)
    client.cookies.set("etl_session", "valid-maker")

    # Force oversized-parent diff-delete path (> _MAX_PRUNE_ACTIVE_REFS) at 10 refs
    monkeypatch.setattr(sync_mod, "_MAX_PRUNE_ACTIVE_REFS", 10)

    r1 = client.post("/api/v1/tenants/tenant-a/projects/proj-1/sync", json={"full_refresh": True})
    assert r1.status_code == 200
    # Per-kind cursors stay strictly isolated (metadata_profiles NOT polluted by gate_rules' 2026-12-02!)
    assert r1.json()["kind_cursors"]["metadata_profiles"] == "2026-12-01T10:00:02+00:00"
    assert r1.json()["kind_cursors"]["gate_rules"] == "2026-12-02T00:00:00+00:00"

    # Manual glossary API rejects reserved synced prefix with 409
    conflict_r = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/glossaries",
        json={
            "items": [
                {
                    "ref_id": "profile:prof-gone#table:t_gone",
                    "title": "Hijack synced table",
                    "content": "Overwrite attempt",
                }
            ]
        },
    )
    assert conflict_r.status_code == 409

    # Now vanish conn-gone, shrink huge parent from 15->12 (still >10), empty proj_custom.json, corrupt keep_on_corrupt.json
    state["include_conn_gone"] = False
    state["huge_tables"] = 12
    proj_glossary.write_text("[]", encoding="utf-8")
    keep_glossary.write_text("{invalid json", encoding="utf-8")

    r2 = client.post("/api/v1/tenants/tenant-a/projects/proj-1/sync", json={"full_refresh": True})
    assert r2.status_code == 200
    assert r2.json()["rag_upsert"]["pruned"] >= 2  # conn-gone + proj_custom + old prof-huge-15 refs

    listed = client.get(
        "/api/v1/tenants/tenant-a/projects/proj-1/knowledge/items",
        params={"include_global": "false"},
    ).json()["items"]
    ref_ids = {row["ref_id"] for row in listed}
    assert not any("prof-gone" in rid for rid in ref_ids)
    assert "glossary:proj:active_order" not in ref_ids
    assert "glossary:proj:keep_me" in ref_ids  # corrupted glossary file NOT wiped!
    assert len([rid for rid in ref_ids if rid.startswith("profile:prof-huge-12#")]) == 12
    assert not any(rid.startswith("profile:prof-huge-15#") for rid in ref_ids)

    # 3. Health reports sync_state_writable and compose.yaml uses named volume + JSON healthcheck
    health = client.get("/api/v1/health").json()
    assert health["status"] == "ok"
    assert health["sync_state_writable"] is True

    compose_path = Path(__file__).resolve().parents[3] / "compose.yaml"
    compose_raw = compose_path.read_text(encoding="utf-8")
    compose = yaml.safe_load(compose_raw)
    assert "fusion_state_data" in compose["volumes"]
    assert "fusion_state_data:/run/fusion" in compose["services"]["fusion-orchestrator"]["volumes"]
    assert "status" in str(compose["services"]["fusion-orchestrator"]["healthcheck"]["test"])

    # 4. Evals credibility checks: expected_proxy skips Faithfulness + target_hit_at_k separated from generic keywords
    evals_dir = str(Path(__file__).resolve().parents[3] / "evals")
    if evals_dir not in sys.path:
        sys.path.insert(0, evals_dir)
    import ragas_eval

    ok_f, reason_f = ragas_eval._select_live_ragas_metrics([{"response_source": "expected_proxy"}])
    assert ok_f is False and reason_f is not None
    ok_real, reason_real = ragas_eval._select_live_ragas_metrics([{"response_source": "actual_generated_plan"}])
    assert ok_real is True and reason_real is None

    off_metrics = ragas_eval.compute_offline_retrieval_metrics(
        [
            {
                "retrieved_contexts": ["Generic doris.write rule only"],
                "expected_keywords": ["ods_orders", "doris.write"],
                "target_keywords": ["ods_orders"],
                "retrieved_source_kinds": ["glossary"],
                "response_source": "actual_generated_plan",
                "retrieval_ms": 5.0,
            }
        ]
    )
    assert off_metrics["hit_at_k"] == 1.0  # generic keyword hit
    assert off_metrics["target_hit_at_k"] == 0.0  # target table metadata missed!
    assert off_metrics["target_mrr"] == 0.0


def test_auth_permission_cache_category_balance_chinese_terms_and_glossary_delete(tmp_path: Path):
    import sys
    from fusion_orchestrator.retrieval_service import (
        extract_conversation_answers,
        extract_exact_terms,
        extract_gate_error_details,
    )

    rag_src = Path(__file__).resolve().parents[2] / "rag-knowledge" / "src"
    if str(rag_src) not in sys.path:
        sys.path.insert(0, str(rag_src))
    from knowledge_platform.app import create_app as create_rag_app
    from knowledge_platform.config import Settings as RagSettings

    # 1. Bracketed Chinese business glossary terms + failed candidate_plan identifiers extracted
    extracted = extract_exact_terms(
        requirement="请按【电商有效GMV订单口径】和「SaaS活跃MRR标准口径」生成同步任务",
        candidate_plan={
            "source": {"table": "ods_retail_orders"},
            "target": {"table": "dwd_retail_orders"},
            "mappings": [{"source": "pay_amount", "target": "order_amount"}],
            "filters": [{"field": "order_status", "equals": "CANCELLED"}],
            "quality": [{"kind": "not_null", "field": "customer_name"}],
        },
    )
    assert "电商有效GMV订单口径" in extracted
    assert "SaaS活跃MRR标准口径" in extracted
    assert "ods_retail_orders" in extracted
    assert "order_amount" in extracted
    assert "order_status" in extracted
    assert "customer_name" in extracted

    # 2. Conversation history answers & gate error detail helpers
    conv_notes = extract_conversation_answers(
        [
            {"role": "assistant", "content": "请确认过滤状态"},
            {"role": "user", "content": "排除 CANCELLED 订单"},
            {"answer": "开启 customer_name 非空校验"},
        ]
    )
    assert "排除 CANCELLED 订单" in conv_notes
    assert "开启 customer_name 非空校验" in conv_notes

    err_details = extract_gate_error_details(
        {
            "passed": False,
            "gates": [
                {"gate": "schema", "passed": False, "errors": [{"code": "nullability", "detail": "customer_name requires not_null"}]}
            ],
        }
    )
    assert err_details == ("customer_name requires not_null",)

    # 3. Category-balanced Top-K selection prevents single-category crowding while keeping rank #0 intact
    crowded_hits = [
        {
            "ref_id": f"glossary:g{i}",
            "source_kind": "glossary",
            "scope": "global_readonly",
            "tenant_id": None,
            "project_id": None,
            "title": f"Glossary {i}",
            "content": f"Glossary rule {i}",
            "score": 0.9 - i * 0.05,
        }
        for i in range(4)
    ] + [
        {
            "ref_id": "profile:p1#table:ods_orders",
            "source_kind": "metadata_summary",
            "scope": "project_scoped",
            "tenant_id": "tenant-a",
            "project_id": "proj-1",
            "title": "ods_orders",
            "content": "Table ods_orders",
            "score": 0.65,
        },
        {
            "ref_id": "rule:doris-swap",
            "source_kind": "engine_rule",
            "scope": "global_readonly",
            "tenant_id": None,
            "project_id": None,
            "title": "Doris swap",
            "content": "Use swap=true",
            "score": 0.60,
        },
    ]
    balanced_refs, _, dropped = assemble_knowledge_refs(
        crowded_hits,
        tenant_id="tenant-a",
        project_id="proj-1",
        max_refs=4,
        category_balance=True,
        floor_categories=("metadata_summary", "glossary", "engine_rule"),
    )
    balanced_kinds = {r["source_kind"] for r in balanced_refs}
    assert len(balanced_refs) == 4
    assert balanced_refs[0]["ref_id"] == "glossary:g0"  # top-1 hit is never displaced
    assert balanced_kinds == {"glossary", "metadata_summary", "engine_rule"}
    assert len(dropped) == 2 and all(d["reason"] == "limit_exceeded" for d in dropped)

    # 4. Short-TTL permission cache + logout immediate eviction + workflow GET + glossary DELETE
    auth_calls = {"projects": 0, "logout": 0}

    def _cached_etl_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/tenants/tenant-a/projects":
            auth_calls["projects"] += 1
            return httpx.Response(200, json=[{"id": "proj-1", "roles": ["maker", "project_admin"]}])
        if path == "/api/logout":
            auth_calls["logout"] += 1
            return httpx.Response(200, json={"ok": True})
        if path == "/api/tenants/tenant-a/projects/proj-1/studio/workflows" and request.method == "GET":
            return httpx.Response(200, json=[{"id": "wf-1", "name": "orders-sync", "status": "ready"}])
        if path == "/api/tenants/tenant-a/projects/proj-1/studio/workflows/wf-1" and request.method == "GET":
            return httpx.Response(200, json={"id": "wf-1", "name": "orders-sync", "status": "ready"})
        return httpx.Response(404)

    managed_token = "fusion-test-managed-token-0123456789abcdef"
    rag_app = create_rag_app(
        RagSettings(
            _env_file=None,
            database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
            jwt_secret="test-jwt-secret-at-least-thirty-two-characters-long",
            managed_knowledge_token=managed_token,
            managed_knowledge_storage="memory",
        )
    )
    settings = Settings(
        _env_file=None,
        etl_base_url="http://etl.test",
        rag_base_url="http://rag.test",
        managed_knowledge_token=managed_token,
        fusion_sync_state_path=str(tmp_path / "sync_cache.json"),
        fusion_auth_cache_ttl_seconds=30.0,
    )
    app = create_app(
        settings,
        etl_client=EtlControlPlaneClient(settings, client=httpx.Client(transport=httpx.MockTransport(_cached_etl_handler))),
        rag_client=RagKnowledgeClient(settings, client=TestClient(rag_app, base_url="http://rag.test")),
        cursor_store=SyncCursorStore(tmp_path / "sync_cache.json"),
    )
    client = TestClient(app)
    client.cookies.set("etl_session", "valid-maker")

    # First call hits ETL /projects; second & third calls hit in-memory short-TTL cache!
    assert client.get("/api/v1/tenants/tenant-a/projects/proj-1/knowledge/items").status_code == 200
    assert auth_calls["projects"] == 1
    assert client.get("/api/v1/tenants/tenant-a/projects/proj-1/studio/workflows").json()[0]["id"] == "wf-1"
    assert client.get("/api/v1/tenants/tenant-a/projects/proj-1/studio/workflows/wf-1").json()["status"] == "ready"
    assert auth_calls["projects"] == 1

    # Glossary upsert + delete lifecycle, plus 409 guard on reserved synced prefix
    up = client.post(
        "/api/v1/tenants/tenant-a/projects/proj-1/glossaries",
        json={"items": [{"ref_id": "glossary:custom:net-gmv", "title": "Net GMV", "content": "Excludes refunds"}]},
    )
    assert up.status_code == 200
    assert client.delete("/api/v1/tenants/tenant-a/projects/proj-1/glossaries/profile:protected").status_code == 409
    del_ok = client.delete("/api/v1/tenants/tenant-a/projects/proj-1/glossaries/glossary:custom:net-gmv")
    assert del_ok.status_code == 200 and del_ok.json()["deleted"] is True
    assert client.delete("/api/v1/tenants/tenant-a/projects/proj-1/glossaries/glossary:custom:net-gmv").status_code == 404

    # Logout immediately evicts cached session permissions -> next call re-verifies against ETL
    assert client.post("/api/v1/auth/logout").status_code == 200
    assert auth_calls["logout"] == 1
    assert client.get("/api/v1/tenants/tenant-a/projects/proj-1/knowledge/items").status_code == 200
    assert auth_calls["projects"] == 2
