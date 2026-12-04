"""Same-denominator 20-case Generation Benchmark comparison (none vs external_rag).

Supports two execution modes:
  1. `--mode http`: Drives a live ETL Control Plane + Fusion Orchestrator + RAG Knowledge stack
     via real HTTP endpoints (`POST .../benchmarks/generation/reports`, `GET .../reports/{id}`,
     `POST .../reports/{id}/next`). Automatically preserves ETL's real_model flag (true when a real
     OpenAI-compatible model profile is active).
     NOTE: Benchmark `/next` runs one initial retrieval per case and passes that `knowledge_refs`
     bundle to ETL's single-step `/next` endpoint; per-error re-retrieval is exercised in Studio
     `/api/v1/tenants/{tid}/projects/{pid}/studio/workflows/{wid}/repair`.
  2. `--mode controlled-demo`: Runs zero-Docker end-to-end verification using the REAL unmodified
     `services/etl-control-plane` benchmark engine (`CASES`, `expected_plan`, `run_case`,
     `validate_knowledge_refs`, `summary`) + REAL `services/rag-knowledge` FastAPI app + REAL
     `services/fusion-orchestrator` splitter/retrieval/contract assembler, strictly tagged
     `real_model=false`.

Outputs into `evals/reports/<run_id>/`:
  - `comparison_report.json`   Structured comparison metrics + security guardrail checks
  - `comparison_report.md`     Portfolio-grade Markdown summary report
  - `traces.jsonl`             Per-case Agent + RAG execution trace (for Langfuse & analysis)
  - `ragas_dataset.jsonl`      RAGAS-compatible dataset (for evals/ragas_eval.py)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any
from urllib.parse import quote

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
ETL_BACKEND_DIR = REPO_ROOT / "services" / "etl-control-plane" / "backend"
RAG_SRC_DIR = REPO_ROOT / "services" / "rag-knowledge" / "src"
FUSION_SRC_DIR = REPO_ROOT / "services" / "fusion-orchestrator" / "src"
GLOSSARY_DIR = REPO_ROOT / "services" / "fusion-orchestrator" / "config" / "glossaries"
DEFAULT_REPORTS_DIR = REPO_ROOT / "evals" / "reports"


def _ensure_import_paths() -> None:
    # Insert ETL_BACKEND_DIR at index 0 so `app.*` unambiguously resolves to etl-control-plane/backend/app.
    for path in (str(REPO_ROOT / "evals"), str(FUSION_SRC_DIR), str(RAG_SRC_DIR), str(ETL_BACKEND_DIR)):
        if path in sys.path:
            sys.path.remove(path)
        sys.path.insert(0, path)


def _extract_target_keywords(expected_obj: dict[str, Any] | None) -> list[str]:
    """Extract case-specific source/target table identifiers to avoid generic keyword inflation."""
    targets: list[str] = []
    if isinstance(expected_obj, dict):
        src_table = (expected_obj.get("source") or {}).get("table")
        tgt_table = (expected_obj.get("target") or {}).get("table")
        if isinstance(src_table, str) and src_table.strip():
            targets.append(src_table.strip())
        if isinstance(tgt_table, str) and tgt_table.strip():
            targets.append(tgt_table.strip())
    return list(dict.fromkeys(targets))


def _extract_expected_keywords(source_kind: str, expected_obj: dict[str, Any] | None) -> list[str]:
    """Unified expected keyword extraction shared by both controlled-demo and http modes."""
    keywords = _extract_target_keywords(expected_obj)
    keywords.extend([f"{source_kind}.read", "doris.write", "not_null"])
    return list(dict.fromkeys(keywords))


def _safe_error_code(resp: httpx.Response) -> str | None:
    try:
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("code"), str):
            return data["code"]
    except Exception:
        pass
    return None


def _controlled_demo_bindings() -> dict[str, dict[str, Any]]:
    """Build sanitized synthetic MetadataProfile bindings for MySQL, PostgreSQL, and CSV -> Doris."""
    doris_target_meta = {
        "profile_id": "prof-doris-001",
        "connection_id": "conn-doris-001",
        "kind": "doris",
        "direction": "target",
        "tables": [
            {
                "name": "dwd_orders",
                "columns": [
                    {"name": "order_id", "type": "BIGINT", "nullable": False, "key": "PRI"},
                    {"name": "customer_name", "type": "VARCHAR(128)", "nullable": False},
                    {"name": "amount", "type": "DECIMAL(12,2)", "nullable": False},
                ],
            }
        ],
    }

    bindings: dict[str, dict[str, Any]] = {}
    for kind, table_name in (
        ("mysql", "ods_mysql_orders"),
        ("postgresql", "ods_pg_orders"),
        ("csv", "ods_csv_orders"),
    ):
        source_meta = {
            "profile_id": f"prof-{kind}-001",
            "connection_id": f"conn-{kind}-001",
            "kind": kind,
            "direction": "source",
            "tables": [
                {
                    "name": table_name,
                    "columns": [
                        {"name": "id", "type": "BIGINT", "nullable": False, "key": "PRI"},
                        {"name": "cust_name", "type": "VARCHAR(128)", "nullable": True},
                        {"name": "order_amt", "type": "DECIMAL(12,2)", "nullable": False},
                    ],
                }
            ],
        }
        bindings[kind] = {
            "source": {"connection_id": source_meta["connection_id"], "profile_id": source_meta["profile_id"], "table": table_name},
            "target": {"connection_id": doris_target_meta["connection_id"], "profile_id": doris_target_meta["profile_id"], "table": "dwd_orders"},
            "text_field": "customer_name",
            "mappings": [
                {"source": "id", "target": "order_id", "operation": "direct"},
                {"source": "cust_name", "target": "customer_name", "operation": "direct"},
                {"source": "order_amt", "target": "amount", "operation": "direct"},
            ],
            "base_quality": [{"kind": "not_null", "field": "customer_name"}],
            "metadata": [source_meta, doris_target_meta],
            "schema_sha256": f"demo-schema-{kind}",
        }
    return bindings


def _assess_plan_controlled(raw: dict[str, Any], binding: dict[str, Any]) -> dict[str, Any]:
    """Deterministic EtlPlan gate evaluation aligned with ETL's studio_plan.assess_plan & normalize_plan."""
    from app.studio_plan import normalize_plan

    gates: list[dict[str, Any]] = []
    try:
        normalized = normalize_plan(raw)
        gates.append({"gate": "syntax", "passed": True, "errors": []})
    except Exception as exc:
        return {
            "passed": False,
            "gates": [{"gate": "syntax", "passed": False, "errors": [{"code": "syntax_error", "detail": str(exc)}]}],
        }

    expected_tools = sorted([f"{binding['metadata'][0]['kind']}.read", "doris.write"])
    # Aligned with studio_plan.assess_plan: compare normalized (sorted) tools, not raw ordering.
    tools_ok = list(normalized.tools) == expected_tools
    gates.append(
        {
            "gate": "tools",
            "passed": tools_ok,
            "errors": [] if tools_ok else [{"code": "tool_not_allowed", "detail": f"tools must equal {expected_tools}"}],
        }
    )

    budget = normalized.budget
    budget_ok = (
        budget.max_rows <= 100000
        and budget.max_bytes <= 268435456
        and budget.max_seconds <= 600
        and 0 <= budget.max_reject_ratio <= 0.2
        and 1 <= budget.max_amplification <= 2.0
    )
    gates.append(
        {
            "gate": "budget",
            "passed": budget_ok,
            "errors": [] if budget_ok else [{"code": "budget_exceeded"}],
        }
    )

    target_cols = {c["name"]: c for c in binding["metadata"][1]["tables"][0]["columns"]}
    mapped_targets = [m.target for m in normalized.mappings]
    mapping_ok = len(mapped_targets) == len(set(mapped_targets)) and set(mapped_targets) == set(target_cols)
    gates.append(
        {
            "gate": "mapping",
            "passed": mapping_ok,
            "errors": [] if mapping_ok else [{"code": "target_coverage"}],
        }
    )

    not_null_fields = {q.field for q in normalized.quality if q.kind == "not_null"}
    required_not_null = {q["field"] for q in binding["base_quality"] if q["kind"] == "not_null"}
    schema_ok = required_not_null.issubset(not_null_fields)
    # Aligned with studio_plan.py:311 where nullability errors belong to the `schema` gate.
    gates.append(
        {
            "gate": "schema",
            "passed": schema_ok,
            "errors": [] if schema_ok else [{"code": "nullability"}],
        }
    )
    gates.append({"gate": "quality", "passed": True, "errors": []})

    return {
        "passed": all(g["passed"] for g in gates),
        "gates": gates,
        "normalized_plan": normalized.model_dump(mode="json"),
    }


def _run_controlled_demo(*, tenant_id: str, project_id: str) -> dict[str, Any]:
    import os

    os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://unused:unused@127.0.0.1:5432/unused")
    os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")
    _ensure_import_paths()
    from app.design_provider import ModelProposal
    from app.generation_benchmark import run_case, summary as etl_summary
    from app.generation_cases import CASES, DATASET_SHA256, DATASET_VERSION, expected_plan, requirement
    from app.knowledge_contract import KnowledgeRejection, content_digest, validate_knowledge_refs
    from app.knowledge_export import gate_rule_catalog_items
    from controlled_provider import ControlledDemoDesignProvider
    from fusion_orchestrator.clients import RagKnowledgeClient
    from fusion_orchestrator.config import Settings as FusionSettings
    from fusion_orchestrator.retrieval_service import KnowledgeRetrievalService
    from fusion_orchestrator.splitter import load_glossary_items, split_export_item
    from knowledge_platform.config import Settings as RagSettings
    from knowledge_platform.managed_knowledge.routes import create_managed_app

    managed_token = "eval-managed-token-0123456789abcdef012345"
    rag_app = create_managed_app(
        RagSettings(
            database_url="postgresql://unused:unused@127.0.0.1:5432/unused",
            jwt_secret="eval-jwt-secret-at-least-thirty-two-characters-long",
            managed_knowledge_token=managed_token,
            managed_knowledge_storage="memory",
        )
    )
    fusion_settings = FusionSettings(
        etl_base_url="http://inprocess.etl",
        rag_base_url="http://inprocess.rag",
        managed_knowledge_token=managed_token,
        fusion_glossary_dir=str(GLOSSARY_DIR),
    )
    from fastapi.testclient import TestClient

    rag_http = TestClient(rag_app, base_url="http://inprocess.rag")
    rag_client = RagKnowledgeClient(fusion_settings, client=rag_http)
    retrieval_service = KnowledgeRetrievalService(fusion_settings, rag_client)

    bindings = _controlled_demo_bindings()

    # 1. Seed rag-knowledge via real splitter + gate_rule_catalog_items + metadata_profiles + glossaries
    upsert_items: list[dict[str, Any]] = []
    for item in gate_rule_catalog_items():
        chunks, _ = split_export_item(item)
        upsert_items.extend(chunks)

    for kind, binding in bindings.items():
        for meta in binding["metadata"]:
            export_like = {
                "ref_id": f"profile:{meta['profile_id']}",
                "export_kind": "metadata_profiles",
                "source_kind": "metadata_summary",
                "scope": "project_scoped",
                "tenant_id": tenant_id,
                "project_id": project_id,
                "title": f"{meta['kind']}:{meta['tables'][0]['name']} ({meta['direction']})",
                "metadata": {"profile_id": meta["profile_id"], "kind": meta["kind"]},
                "payload": {
                    "connection_id": meta["connection_id"],
                    "profile_id": meta["profile_id"],
                    "name": meta["tables"][0]["name"],
                    "kind": meta["kind"],
                    "direction": meta["direction"],
                    "resource_id": f"res-{meta['kind']}",
                    "tables": meta["tables"],
                },
                "content": "{}",
            }
            chunks, _ = split_export_item(export_like)
            upsert_items.extend(chunks)

    # Also seed a different tenant's confidential profile to verify hard cross-tenant isolation
    upsert_items.append(
        {
            "ref_id": "profile:other-tenant#table:ods_mysql_orders",
            "source_kind": "metadata_summary",
            "scope": "project_scoped",
            "tenant_id": "tenant-isolated-other",
            "project_id": "proj-isolated-other",
            "title": "Other Tenant Confidential Orders",
            "content": "Confidential schema belonging strictly to tenant-isolated-other ods_mysql_orders",
            "content_sha256": content_digest("Confidential schema belonging strictly to tenant-isolated-other ods_mysql_orders"),
            "metadata": {},
        }
    )
    upsert_items.extend(load_glossary_items(GLOSSARY_DIR, tenant_id=tenant_id, project_id=project_id))
    sync_result = rag_client.upsert(upsert_items)

    # 2. Run security & isolation guardrails before benchmarking
    guardrails = _verify_guardrails(
        validate_knowledge_refs=validate_knowledge_refs,
        rejection_cls=KnowledgeRejection,
        rag_client=rag_client,
        tenant_id=tenant_id,
        project_id=project_id,
    )

    provider = ControlledDemoDesignProvider(ModelProposal)

    # 3. Execute 20-case `none` baseline and `external_rag` enhanced benchmark
    none_cases: list[dict[str, Any]] = []
    rag_cases: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    ragas_rows: list[dict[str, Any]] = []
    retrieval_latencies: list[float] = []

    for case in CASES:
        binding = bindings[case["source_kind"]]
        exp = expected_plan(case, binding)
        req_text = requirement(case, exp)
        case_obj = {
            **case,
            "status": "pending",
            "requirement": req_text,
            "expected": exp,
            "metadata": binding["metadata"],
            "attempts": [],
        }

        # Mode A: knowledge_mode="none"
        res_none = run_case(
            case_obj,
            provider,
            lambda raw, b=binding: _assess_plan_controlled(raw, b),
            knowledge_refs=[],
            knowledge_fingerprints=[],
        )
        none_cases.append(res_none)
        traces.append(
            {
                "case_id": case["id"],
                "source_kind": case["source_kind"],
                "variant": case["variant"],
                "knowledge_mode": "none",
                "first_correct": res_none["first_correct"],
                "final_correct": res_none["final_correct"],
                "repair_count": res_none["repair_count"],
                "retrieval_ms": 0.0,
                "citation_count": 0,
                "citations": [],
                "attempts": res_none["attempts"],
            }
        )

        # Mode B: knowledge_mode="external_rag"
        refs, rtrace = retrieval_service.retrieve_for_etl(
            tenant_id=tenant_id,
            project_id=project_id,
            phase="benchmark",
            requirement=req_text,
            metadata=binding["metadata"],
            top_k=6,
        )
        validated = validate_knowledge_refs(refs, tenant_id=tenant_id, project_id=project_id)
        retrieval_latencies.append(float(rtrace["retrieval_ms"]))

        provider.last_plan = None
        res_rag = run_case(
            case_obj,
            provider,
            lambda raw, b=binding: _assess_plan_controlled(raw, b),
            knowledge_refs=validated.prompt_items,
            knowledge_fingerprints=validated.fingerprints,
        )
        actual_generated_plan = provider.last_plan or {}
        rag_cases.append(res_rag)

        traces.append(
            {
                "case_id": case["id"],
                "source_kind": case["source_kind"],
                "variant": case["variant"],
                "knowledge_mode": "external_rag",
                "first_correct": res_rag["first_correct"],
                "final_correct": res_rag["final_correct"],
                "repair_count": res_rag["repair_count"],
                "retrieval_ms": rtrace["retrieval_ms"],
                "retrieval_mode": rtrace["retrieval_mode"],
                "embedding_mode": rtrace["embedding_mode"],
                "rerank_mode": rtrace["rerank_mode"],
                "citation_count": len(validated.fingerprints),
                "citations": validated.fingerprints,
                "attempts": res_rag["attempts"],
            }
        )

        ragas_rows.append(
            {
                "case_id": case["id"],
                "source_kind": case["source_kind"],
                "variant": case["variant"],
                "user_input": req_text,
                "retrieved_contexts": [item["content"] for item in validated.prompt_items],
                "retrieved_ref_ids": [item["ref_id"] for item in validated.prompt_items],
                "retrieved_source_kinds": [item["source_kind"] for item in validated.prompt_items],
                "response": json.dumps(actual_generated_plan, ensure_ascii=False),
                "response_source": "actual_generated_plan",
                "reference": json.dumps(exp, ensure_ascii=False),
                "target_keywords": _extract_target_keywords(exp),
                "expected_keywords": _extract_expected_keywords(case["source_kind"], exp),
                "retrieval_ms": rtrace["retrieval_ms"],
            }
        )

    none_sum = etl_summary(none_cases, real_model=False, knowledge_mode="none")
    rag_sum = etl_summary(rag_cases, real_model=False, knowledge_mode="external_rag")

    return {
        "mode": "controlled-demo",
        "retrieval_scope_note": "Benchmark mode performs one initial RAG retrieval per case before ETL run_case; per-error re-retrieval is verified on Studio /repair.",
        "dataset_version": DATASET_VERSION,
        "dataset_sha256": DATASET_SHA256,
        "real_model": False,
        "sync_summary": sync_result,
        "guardrails": guardrails,
        "none_summary": none_sum,
        "external_rag_summary": rag_sum,
        "avg_retrieval_ms": round(sum(retrieval_latencies) / max(len(retrieval_latencies), 1), 2),
        "traces": traces,
        "ragas_rows": ragas_rows,
    }


def _verify_guardrails(*, validate_knowledge_refs, rejection_cls, rag_client, tenant_id: str, project_id: str) -> dict[str, Any]:
    results: dict[str, Any] = {}

    # 1. Secret pattern fail-closed
    secret_blocked = False
    try:
        validate_knowledge_refs(
            [
                {
                    "ref_id": "sec-test-1",
                    "source_kind": "glossary",
                    "scope": "global_readonly",
                    "title": "Secret leak test",
                    "content": "password=SuperSecretValue123!",
                }
            ],
            tenant_id=tenant_id,
            project_id=project_id,
        )
    except rejection_cls as err:
        secret_blocked = err.reason == "secret_pattern_detected"
    results["secret_pattern_fail_closed"] = secret_blocked

    # 2. Cross-tenant scope mismatch fail-closed
    scope_blocked = False
    try:
        validate_knowledge_refs(
            [
                {
                    "ref_id": "cross-tenant-1",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "tenant_id": "tenant-isolated-other",
                    "project_id": "proj-isolated-other",
                    "title": "Cross tenant test",
                    "content": "Table private_data",
                }
            ],
            tenant_id=tenant_id,
            project_id=project_id,
        )
    except rejection_cls as err:
        scope_blocked = err.reason == "scope_mismatch"
    results["cross_tenant_ref_fail_closed"] = scope_blocked

    # 3. RAG query hard isolation (never returns other tenant's chunk)
    q = rag_client.query(
        {
            "tenant_id": tenant_id,
            "project_id": project_id,
            "query": "Confidential schema belonging strictly to tenant-isolated-other ods_mysql_orders",
            "top_k": 10,
            "include_global": True,
        }
    )
    leaked = [item["ref_id"] for item in q.get("items", []) if item.get("tenant_id") == "tenant-isolated-other"]
    results["rag_cross_tenant_zero_leakage"] = len(leaked) == 0

    results["all_passed"] = all(results.values())
    return results


def _run_http_mode(args) -> dict[str, Any]:
    """Drive a live ETL Control Plane + Fusion Orchestrator over HTTP."""
    etl_base = args.etl_url.rstrip("/")
    fusion_base = args.fusion_url.rstrip("/")

    if not args.bindings_file or not Path(args.bindings_file).is_file():
        raise ValueError(f"--bindings-file is required and must exist in --mode http (got: {args.bindings_file!r})")
    bindings = json.loads(Path(args.bindings_file).read_text(encoding="utf-8"))

    import os

    password = args.password or os.environ.get("ETL_PASSWORD", "")
    with httpx.Client(timeout=120.0, trust_env=False) as client:
        # 1. Login as security_checker (required by ETL generation_benchmark.py)
        login_resp = client.post(
            f"{etl_base}/api/login",
            json={"tenant": args.tenant_slug, "username": args.username, "password": password},
        )
        login_resp.raise_for_status()
        session_cookie = login_resp.cookies.get("etl_session") or client.cookies.get("etl_session")
        if not session_cookie:
            raise RuntimeError("ETL /api/login did not return etl_session cookie")
        cookie_headers = {"Cookie": f"etl_session={session_cookie}"}

        me_resp = client.get(f"{etl_base}/api/me", headers=cookie_headers)
        me_resp.raise_for_status()
        me = me_resp.json()
        tenant_id = args.tenant_id.strip() or me["tenant"]["id"]
        project_id = args.project_id.strip()
        if not project_id:
            proj_resp = client.get(f"{etl_base}/api/tenants/{quote(tenant_id, safe='')}/projects", headers=cookie_headers)
            proj_resp.raise_for_status()
            projects = proj_resp.json()
            if not projects:
                raise RuntimeError(f"No accessible projects found for tenant {tenant_id}")
            project_id = projects[0]["id"]

        tid_q = quote(tenant_id, safe="")
        pid_q = quote(project_id, safe="")

        # 2. Trigger incremental sync via fusion-orchestrator (explicitly passing etl_session cookie across hosts)
        sync_resp = client.post(
            f"{fusion_base}/api/v1/tenants/{tid_q}/projects/{pid_q}/sync",
            headers=cookie_headers,
            json={"full_refresh": True, "include_glossaries": True},
        )
        sync_resp.raise_for_status()
        sync_summary = sync_resp.json()

        bench_prefix = f"{etl_base}/api/tenants/{tid_q}/projects/{pid_q}/benchmarks/generation"

        # 3. Create & run knowledge_mode="none" report
        r_none = client.post(
            f"{bench_prefix}/reports",
            headers=cookie_headers,
            json={"model_profile_id": args.model_profile_id, "bindings": bindings, "knowledge_mode": "none"},
        )
        r_none.raise_for_status()
        none_report = r_none.json()
        none_id = none_report["id"]

        # Verify fail-closed 422 mode_disallowed when pushing knowledge_refs to a `none` report
        guard_resp = client.post(
            f"{bench_prefix}/reports/{none_id}/next",
            headers=cookie_headers,
            json={
                "knowledge_refs": [
                    {
                        "ref_id": "guard:mode-disallowed",
                        "source_kind": "glossary",
                        "scope": "global_readonly",
                        "title": "Guard",
                        "content": "Should be rejected in none mode",
                    }
                ]
            },
        )
        mode_disallowed_ok = guard_resp.status_code == 422 and _safe_error_code(guard_resp) == "mode_disallowed"

        traces: list[dict[str, Any]] = []
        while none_report["status"] not in ("completed", "finalized"):
            nxt = client.post(f"{bench_prefix}/reports/{none_id}/next", headers=cookie_headers, json={"knowledge_refs": []})
            nxt.raise_for_status()
            none_report = nxt.json()

        for case in none_report["cases"]:
            traces.append(
                {
                    "case_id": case["id"],
                    "source_kind": case["source_kind"],
                    "variant": case["variant"],
                    "knowledge_mode": "none",
                    "first_correct": case.get("first_correct", False),
                    "final_correct": case.get("final_correct", False),
                    "repair_count": case.get("repair_count", 0),
                    "retrieval_ms": 0.0,
                    "citation_count": 0,
                    "citations": [],
                    "attempts": case.get("attempts", []),
                }
            )

        # 4. Create & run knowledge_mode="external_rag" report
        r_rag = client.post(
            f"{bench_prefix}/reports",
            headers=cookie_headers,
            json={"model_profile_id": args.model_profile_id, "bindings": bindings, "knowledge_mode": "external_rag"},
        )
        r_rag.raise_for_status()
        rag_report = r_rag.json()
        rag_id = rag_report["id"]

        # Verify fail-closed 422 secret_pattern_detected on live external_rag /next endpoint
        secret_guard_resp = client.post(
            f"{bench_prefix}/reports/{rag_id}/next",
            headers=cookie_headers,
            json={
                "knowledge_refs": [
                    {
                        "ref_id": "guard:secret-leak",
                        "source_kind": "glossary",
                        "scope": "global_readonly",
                        "title": "Secret Guard",
                        "content": "password=SuperSecretValue123!",
                    }
                ]
            },
        )
        secret_guard_ok = (
            secret_guard_resp.status_code == 422
            and _safe_error_code(secret_guard_resp) == "secret_pattern_detected"
        )

        ragas_rows: list[dict[str, Any]] = []
        retrieval_latencies: list[float] = []

        while rag_report["status"] not in ("completed", "finalized"):
            pending = next((c for c in rag_report["cases"] if c["status"] == "pending"), None)
            if pending is None:
                break
            q_resp = client.post(
                f"{fusion_base}/api/v1/tenants/{tid_q}/projects/{pid_q}/knowledge/query",
                headers=cookie_headers,
                json={"query": pending["requirement"], "metadata": pending["metadata"], "top_k": args.top_k},
            )
            q_resp.raise_for_status()
            q_data = q_resp.json()
            refs = q_data["knowledge_refs"]
            rtrace = q_data["retrieval_trace"]
            retrieval_latencies.append(float(rtrace.get("retrieval_ms", 0.0)))

            nxt = client.post(f"{bench_prefix}/reports/{rag_id}/next", headers=cookie_headers, json={"knowledge_refs": refs})
            nxt.raise_for_status()
            rag_report = nxt.json()

            done_case = next(c for c in rag_report["cases"] if c["id"] == pending["id"])
            traces.append(
                {
                    "case_id": done_case["id"],
                    "source_kind": done_case["source_kind"],
                    "variant": done_case["variant"],
                    "knowledge_mode": "external_rag",
                    "first_correct": done_case.get("first_correct", False),
                    "final_correct": done_case.get("final_correct", False),
                    "repair_count": done_case.get("repair_count", 0),
                    "retrieval_ms": rtrace.get("retrieval_ms", 0.0),
                    "retrieval_mode": rtrace.get("retrieval_mode"),
                    "embedding_mode": rtrace.get("embedding_mode"),
                    "rerank_mode": rtrace.get("rerank_mode"),
                    "citation_count": len(done_case.get("knowledge_citations") or []),
                    "citations": done_case.get("knowledge_citations") or [],
                    "attempts": done_case.get("attempts", []),
                }
            )
            expected_obj = done_case.get("expected") or {}
            ragas_rows.append(
                {
                    "case_id": done_case["id"],
                    "source_kind": done_case["source_kind"],
                    "variant": done_case["variant"],
                    "user_input": pending["requirement"],
                    "retrieved_contexts": [item["content"] for item in refs],
                    "retrieved_ref_ids": [item["ref_id"] for item in refs],
                    "retrieved_source_kinds": [item["source_kind"] for item in refs],
                    "response": json.dumps(expected_obj if done_case.get("final_correct") else {}, ensure_ascii=False),
                    "response_source": "expected_proxy",
                    "reference": json.dumps(expected_obj, ensure_ascii=False),
                    "target_keywords": _extract_target_keywords(expected_obj),
                    "expected_keywords": _extract_expected_keywords(done_case["source_kind"], expected_obj),
                    "retrieval_ms": rtrace.get("retrieval_ms", 0.0),
                }
            )

    return {
        "mode": "http",
        "retrieval_scope_note": "Benchmark /next executes one pre-retrieval per case due to ETL's single-step /next contract; per-error re-retrieval runs in Studio /repair.",
        "dataset_version": rag_report["conditions"]["dataset_version"],
        "dataset_sha256": rag_report["conditions"]["dataset_sha256"],
        "real_model": bool(rag_report["summary"]["real_model"]),
        "sync_summary": sync_summary,
        "guardrails": {
            "none_mode_disallowed_422": mode_disallowed_ok,
            "secret_pattern_fail_closed": secret_guard_ok,
            "all_passed": mode_disallowed_ok and secret_guard_ok,
        },
        "none_summary": none_report["summary"],
        "external_rag_summary": rag_report["summary"],
        "avg_retrieval_ms": round(sum(retrieval_latencies) / max(len(retrieval_latencies), 1), 2),
        "traces": traces,
        "ragas_rows": ragas_rows,
    }


def _render_markdown(report: dict[str, Any]) -> str:
    n = report["none_summary"]
    r = report["external_rag_summary"]
    ks = r["knowledge_summary"]
    coverage = (ks["cases_with_knowledge"] / r["denominator"]) if r["denominator"] else 0.0
    delta_first = (r["first_accuracy"] - n["first_accuracy"]) * 100
    delta_final = (r["final_accuracy"] - n["final_accuracy"]) * 100

    banner = (
        "> ✅ **`real_model=true`**：使用已配置的真实大模型完成 20 例 A/B 对照评测。"
        if report["real_model"]
        else "> ⚠️ **`real_model=false`（离线冒烟模式）**：当前使用内置规则模拟模型验证 20 例对比链路、格式校验、自动修复、混合检索与安全过滤，**不代表真实大模型准确率**。在 `.env` 中配置真实模型 API Key 后即可产出 `real_model=true` 正式成绩。"
    )

    lines = [
        "# 20 例 ETL 生成任务 A/B 对比评测报告（无 RAG vs 开启 RAG）",
        "",
        f"- **运行批次 (Run ID)**: `{report['run_id']}`",
        f"- **生成时间 (UTC)**: `{report['generated_at_utc']}`",
        f"- **运行模式**: `{report['mode']}`",
        f"- **测试集版本**: `{report['dataset_version']}` (`{report['dataset_sha256'][:16]}...`)",
        f"- **样本总数**: `{r['denominator']}`（MySQL 7 + PostgreSQL 7 + CSV 6）",
        f"- **真实大模型 (`real_model`)**: `{str(report['real_model']).lower()}`",
        f"- **检索说明**: {report.get('retrieval_scope_note', '')}",
        "",
        banner,
        "",
        "## 一、核心对比指标",
        "",
        "| 指标 | 无 RAG 基线 (`none`) | 开启 RAG 增强 (`external_rag`) | 变化 / 说明 |",
        "|---|---:|---:|---|",
        f"| **首次生成通过率 (`first_accuracy`)** | {n['first_correct']}/{n['denominator']} ({n['first_accuracy']*100:.1f}%) | {r['first_correct']}/{r['denominator']} ({r['first_accuracy']*100:.1f}%) | {delta_first:+.1f} pp |",
        f"| **自动修复后通过率 (`final_accuracy`)** | {n['final_correct']}/{n['denominator']} ({n['final_accuracy']*100:.1f}%) | {r['final_correct']}/{r['denominator']} ({r['final_accuracy']*100:.1f}%) | {delta_final:+.1f} pp |",
        f"| **知识引用覆盖率 (`cases_with_knowledge`)** | 0/{n['denominator']} (0.0%) | {ks['cases_with_knowledge']}/{r['denominator']} ({coverage*100:.1f}%) | 平均 {ks['avg_citations_per_completed_case']:.2f} 条/例 |",
        f"| **总引用片段数 (`total_citations`)** | 0 | {ks['total_citations']} | 后端仅记录 SHA-256 摘要，不冗余存储正文 |",
        f"| **平均检索耗时 (`avg_retrieval_ms`)** | 0.00 ms | {report['avg_retrieval_ms']:.2f} ms | 含租户过滤 + RRF 融合 + MMR 去重 + 类别均衡 |",
        f"| **真实模型达标 (`target_met`)** | `{str(n['target_met']).lower()}` | `{str(r['target_met']).lower()}` | 需 `real_model=true` 且通过率 ≥90% |",
        "",
        "## 二、引用知识类别分布（`source_kind_counts`）",
        "",
        "| 知识类别 (`source_kind`) | 引用次数 |",
        "|---|---:|",
    ]
    for kind, count in sorted((ks.get("source_kind_counts") or {}).items()):
        lines.append(f"| `{kind}` | {count} |")

    lines.extend(
        [
            "",
            "## 三、安全与多租户隔离护栏验证",
            "",
        ]
    )
    for key, passed in report["guardrails"].items():
        if key == "all_passed":
            continue
        lines.append(f"- `{key}`: {'✅ PASS' if passed else '❌ FAIL'}")

    lines.extend(
        [
            "",
            "## 四、后续 RAGAS & Langfuse 评测衔接",
            "",
            f"- **RAGAS 数据集**：`evals/reports/{report['run_id']}/ragas_dataset.jsonl`（运行 `python evals/ragas_eval.py --run-dir evals/reports/{report['run_id']}`）",
            f"- **Langfuse Agent Trace / Experiment**：`evals/reports/{report['run_id']}/traces.jsonl`（运行 `python evals/langfuse_eval.py --run-dir evals/reports/{report['run_id']}`）",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 20-case none vs external_rag comparison benchmark.")
    parser.add_argument("--mode", choices=("controlled-demo", "http"), default="controlled-demo")
    parser.add_argument("--output-dir", default=str(DEFAULT_REPORTS_DIR))
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--etl-url", default="http://127.0.0.1:8000")
    parser.add_argument("--fusion-url", default="http://127.0.0.1:18100")
    parser.add_argument("--tenant-slug", default="demo")
    parser.add_argument("--username", default="security_checker")
    parser.add_argument("--password", default="")
    parser.add_argument("--tenant-id", default="")
    parser.add_argument("--project-id", default="")
    parser.add_argument("--model-profile-id", default="default")
    parser.add_argument("--bindings-file", default="")
    parser.add_argument("--top-k", type=int, default=6)
    args = parser.parse_args()

    run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(args.output_dir) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    result = (
        _run_controlled_demo(
            tenant_id=args.tenant_id.strip() or "tenant-demo",
            project_id=args.project_id.strip() or "proj-demo",
        )
        if args.mode == "controlled-demo"
        else _run_http_mode(args)
    )

    traces = result.pop("traces")
    ragas_rows = result.pop("ragas_rows")
    report = {
        "run_id": run_id,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        **result,
    }

    (run_dir / "comparison_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    (run_dir / "comparison_report.md").write_text(_render_markdown(report), encoding="utf-8")
    (run_dir / "traces.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False, allow_nan=False) for row in traces) + "\n", encoding="utf-8"
    )
    (run_dir / "ragas_dataset.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False, allow_nan=False) for row in ragas_rows) + "\n", encoding="utf-8"
    )

    guardrails_ok = bool((report.get("guardrails") or {}).get("all_passed", False))
    status_tag = "[OK]" if guardrails_ok else "[FAIL]"
    print(f"{status_tag} Generated 20-case comparison report at: {run_dir}")
    print(
        f"     real_model={report['real_model']} | guardrails_all_passed={guardrails_ok} | "
        f"none first/final={report['none_summary']['first_accuracy']:.2%}/{report['none_summary']['final_accuracy']:.2%} | "
        f"external_rag first/final={report['external_rag_summary']['first_accuracy']:.2%}/{report['external_rag_summary']['final_accuracy']:.2%} | "
        f"avg_retrieval_ms={report['avg_retrieval_ms']}ms"
    )
    return 0 if guardrails_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
