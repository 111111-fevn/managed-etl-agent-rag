"""Live real-model (DeepSeek + PG pgvector BGE-M3 + pg_search BM25) evaluation runner.

Runs authentic `real_model=true` A/B comparisons (`knowledge_mode="none"` vs `"external_rag"`)
against the live Docker Compose stack (etl-api + rag-api + rag-embedding BGE-M3 + fusion-orchestrator)
while keeping `services/etl-control-plane` strictly zero-intrusion.

Supports two benchmark suites:
  - `domain10`: 10 multi-industry enterprise ETL cases (Ecommerce GMV, SaaS MRR, Logistics 3PL,
    Financial Ledger ASC 606, CRM Master Data across MySQL/PostgreSQL/CSV -> Doris) compiled from
    public DWH/Doris/SeaTunnel references where requirements use real business glossary jargon.
    Also exercises per-error re-retrieval (`error_re_retrieval`) on gate failures!
  - `standard20`: The unmodified 20-case `generation-v1.0.0` benchmark from etl-control-plane
    driven by the real OpenAICompatibleProvider (DeepSeek) + live PG BGE-M3 hybrid RAG.

Outputs standard artifacts compatible with `evals/ragas_eval.py` (with `response_source=actual_generated_plan`
so live RAGAS Faithfulness / ContextPrecision / ContextRecall all run) and `evals/langfuse_eval.py`.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from time import perf_counter
from typing import Any
from urllib.parse import quote

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
ETL_BACKEND_DIR = REPO_ROOT / "services" / "etl-control-plane" / "backend"
FUSION_SRC_DIR = REPO_ROOT / "services" / "fusion-orchestrator" / "src"
FIXTURES_DIR = REPO_ROOT / "evals" / "fixtures"
DEFAULT_REPORTS_DIR = REPO_ROOT / "evals" / "reports"

for p in (str(REPO_ROOT / "evals"), str(FUSION_SRC_DIR), str(ETL_BACKEND_DIR)):
    if p in sys.path:
        sys.path.remove(p)
    sys.path.insert(0, p)

from _env_utils import load_root_dotenv  # noqa: E402
from fusion_orchestrator.contract import assemble_knowledge_refs, content_digest  # noqa: E402
from fusion_orchestrator.retrieval_service import extract_exact_terms, extract_failed_gates_and_errors  # noqa: E402


def _col(name: str, typ: str, nullable: bool = True, key: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"name": name, "type": typ, "nullable": nullable}
    if key:
        out["key"] = key
    return out


def _build_domain10_suite() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build 10 realistic multi-industry cases + metadata summary chunks for RAG indexing."""
    schemas = {
        "retail": (
            {
                "profile_id": "prof-mysql-retail",
                "connection_id": "conn-mysql-retail",
                "kind": "mysql",
                "direction": "source",
                "tables": [
                    {
                        "name": "ods_retail_orders",
                        "columns": [
                            _col("order_id", "BIGINT", False, "PRI"),
                            _col("cust_name", "VARCHAR(128)", True),
                            _col("channel_code", "VARCHAR(64)", True),
                            _col("pay_amount", "DECIMAL(12,2)", False),
                            _col("order_status", "VARCHAR(32)", False),
                        ],
                    }
                ],
            },
            {
                "profile_id": "prof-doris-retail",
                "connection_id": "conn-doris-retail",
                "kind": "doris",
                "direction": "target",
                "tables": [
                    {
                        "name": "dwd_retail_orders",
                        "columns": [
                            _col("order_id", "BIGINT", False, "PRI"),
                            _col("customer_name", "VARCHAR(128)", False),
                            _col("channel_code", "VARCHAR(64)", False),
                            _col("order_amount", "DECIMALV3(12,2)", False),
                        ],
                    }
                ],
            },
            [
                {"source": "order_id", "target": "order_id", "operation": "direct"},
                {"source": "cust_name", "target": "customer_name", "operation": "direct"},
                {"source": "channel_code", "target": "channel_code", "operation": "direct"},
                {"source": "pay_amount", "target": "order_amount", "operation": "direct"},
            ],
        ),
        "saas": (
            {
                "profile_id": "prof-pg-saas",
                "connection_id": "conn-pg-saas",
                "kind": "postgresql",
                "direction": "source",
                "tables": [
                    {
                        "name": "ods_saas_subscriptions",
                        "columns": [
                            _col("sub_id", "BIGINT", False, "PRI"),
                            _col("plan_tier", "VARCHAR(64)", True),
                            _col("mrr_amt", "DECIMAL(12,2)", False),
                            _col("seats", "INT", False),
                            _col("sub_status", "VARCHAR(32)", False),
                        ],
                    }
                ],
            },
            {
                "profile_id": "prof-doris-saas",
                "connection_id": "conn-doris-saas",
                "kind": "doris",
                "direction": "target",
                "tables": [
                    {
                        "name": "dwd_saas_mrr_fact",
                        "columns": [
                            _col("subscription_id", "BIGINT", False, "PRI"),
                            _col("plan_tier", "VARCHAR(64)", False),
                            _col("mrr_amount", "DECIMALV3(12,2)", False),
                            _col("seat_count", "INT", False),
                        ],
                    }
                ],
            },
            [
                {"source": "sub_id", "target": "subscription_id", "operation": "direct"},
                {"source": "plan_tier", "target": "plan_tier", "operation": "direct"},
                {"source": "mrr_amt", "target": "mrr_amount", "operation": "direct"},
                {"source": "seats", "target": "seat_count", "operation": "direct"},
            ],
        ),
        "logistics": (
            {
                "profile_id": "prof-mysql-logistics",
                "connection_id": "conn-mysql-logistics",
                "kind": "mysql",
                "direction": "source",
                "tables": [
                    {
                        "name": "ods_logistics_shipments",
                        "columns": [
                            _col("shipment_id", "BIGINT", False, "PRI"),
                            _col("carrier_code", "VARCHAR(64)", True),
                            _col("tracking_no", "VARCHAR(64)", True),
                            _col("freight_fee", "DECIMAL(12,2)", False),
                            _col("ship_status", "VARCHAR(32)", False),
                        ],
                    }
                ],
            },
            {
                "profile_id": "prof-doris-logistics",
                "connection_id": "conn-doris-logistics",
                "kind": "doris",
                "direction": "target",
                "tables": [
                    {
                        "name": "dwd_logistics_fulfillment",
                        "columns": [
                            _col("shipment_id", "BIGINT", False, "PRI"),
                            _col("carrier_code", "VARCHAR(64)", False),
                            _col("tracking_no", "VARCHAR(64)", False),
                            _col("freight_cost", "DECIMALV3(12,2)", False),
                        ],
                    }
                ],
            },
            [
                {"source": "shipment_id", "target": "shipment_id", "operation": "direct"},
                {"source": "carrier_code", "target": "carrier_code", "operation": "direct"},
                {"source": "tracking_no", "target": "tracking_no", "operation": "direct"},
                {"source": "freight_fee", "target": "freight_cost", "operation": "direct"},
            ],
        ),
        "finance_pg": (
            {
                "profile_id": "prof-pg-gl",
                "connection_id": "conn-pg-gl",
                "kind": "postgresql",
                "direction": "source",
                "tables": [
                    {
                        "name": "ods_gl_journal_entries",
                        "columns": [
                            _col("entry_id", "BIGINT", False, "PRI"),
                            _col("gl_acct", "VARCHAR(64)", True),
                            _col("rec_amount", "DECIMAL(14,2)", False),
                            _col("entry_status", "VARCHAR(32)", False),
                        ],
                    }
                ],
            },
            {
                "profile_id": "prof-doris-gl",
                "connection_id": "conn-doris-gl",
                "kind": "doris",
                "direction": "target",
                "tables": [
                    {
                        "name": "dwd_gl_revenue_ledger",
                        "columns": [
                            _col("entry_id", "BIGINT", False, "PRI"),
                            _col("gl_account_code", "VARCHAR(64)", False),
                            _col("recognized_amount", "DECIMALV3(14,2)", False),
                        ],
                    }
                ],
            },
            [
                {"source": "entry_id", "target": "entry_id", "operation": "direct"},
                {"source": "gl_acct", "target": "gl_account_code", "operation": "direct"},
                {"source": "rec_amount", "target": "recognized_amount", "operation": "direct"},
            ],
        ),
        "finance_csv": (
            {
                "profile_id": "prof-csv-gl",
                "connection_id": "conn-csv-gl",
                "kind": "csv",
                "direction": "source",
                "tables": [
                    {
                        "name": "ods_csv_deferred_rev",
                        "columns": [
                            _col("entry_id", "BIGINT", False, "PRI"),
                            _col("gl_acct", "VARCHAR(64)", True),
                            _col("rec_amount", "DECIMAL(14,2)", False),
                            _col("entry_status", "VARCHAR(32)", False),
                        ],
                    }
                ],
            },
            {
                "profile_id": "prof-doris-gl",
                "connection_id": "conn-doris-gl",
                "kind": "doris",
                "direction": "target",
                "tables": [
                    {
                        "name": "dwd_gl_revenue_ledger",
                        "columns": [
                            _col("entry_id", "BIGINT", False, "PRI"),
                            _col("gl_account_code", "VARCHAR(64)", False),
                            _col("recognized_amount", "DECIMALV3(14,2)", False),
                        ],
                    }
                ],
            },
            [
                {"source": "entry_id", "target": "entry_id", "operation": "direct"},
                {"source": "gl_acct", "target": "gl_account_code", "operation": "direct"},
                {"source": "rec_amount", "target": "recognized_amount", "operation": "direct"},
            ],
        ),
        "crm_csv": (
            {
                "profile_id": "prof-csv-crm",
                "connection_id": "conn-csv-crm",
                "kind": "csv",
                "direction": "source",
                "tables": [
                    {
                        "name": "ods_csv_crm_customers",
                        "columns": [
                            _col("cust_id", "BIGINT", False, "PRI"),
                            _col("org_name", "VARCHAR(128)", True),
                            _col("segment_code", "VARCHAR(64)", True),
                        ],
                    }
                ],
            },
            {
                "profile_id": "prof-doris-crm",
                "connection_id": "conn-doris-crm",
                "kind": "doris",
                "direction": "target",
                "tables": [
                    {
                        "name": "dim_crm_customer",
                        "columns": [
                            _col("customer_id", "BIGINT", False, "PRI"),
                            _col("org_name", "VARCHAR(128)", False),
                            _col("segment_code", "VARCHAR(64)", False),
                        ],
                    }
                ],
            },
            [
                {"source": "cust_id", "target": "customer_id", "operation": "direct"},
                {"source": "org_name", "target": "org_name", "operation": "direct"},
                {"source": "segment_code", "target": "segment_code", "operation": "direct"},
            ],
        ),
    }

    def _mk_case(
        cid: str,
        schema_key: str,
        variant: str,
        jargon_name: str,
        *,
        filters: list[dict[str, Any]],
        cleaning: list[dict[str, Any]],
        quality: list[dict[str, Any]],
        budget: dict[str, Any],
        allow_empty: bool,
        target_keywords: list[str],
    ) -> dict[str, Any]:
        src_meta, tgt_meta, mappings = schemas[schema_key]
        src_table = src_meta["tables"][0]["name"]
        tgt_table = tgt_meta["tables"][0]["name"]
        src_kind = src_meta["kind"]
        expected = {
            "version": "etl-plan-v1",
            "mode": "bounded_full",
            "allow_empty": allow_empty,
            "source": {"connection_id": src_meta["connection_id"], "profile_id": src_meta["profile_id"], "table": src_table},
            "target": {"connection_id": tgt_meta["connection_id"], "profile_id": tgt_meta["profile_id"], "table": tgt_table},
            "mappings": deepcopy(mappings),
            "quality": deepcopy(quality),
            "cleaning": deepcopy(cleaning),
            "filters": deepcopy(filters),
            "budget": deepcopy(budget),
            "tools": sorted([f"{src_kind}.read", "doris.write"]),
        }
        # Notice: The user requirement intentionally cites the enterprise jargon name instead of spelling out
        # hidden filter values, numeric bounds, trim fields, allow_empty, and tightened budgets.
        # Without RAG, the LLM cannot know these private business definitions!
        req_text = (
            f"请按企业标准【{jargon_name}】创建一个有界全量（bounded_full）ETL 同步计划："
            f"从 {src_kind} 源表 {src_table}（connection_id={src_meta['connection_id']}, profile_id={src_meta['profile_id']}）"
            f"同步到 Doris 目标表 {tgt_table}（connection_id={tgt_meta['connection_id']}, profile_id={tgt_meta['profile_id']}）。"
            f"字段映射对为 {json.dumps([[m['source'], m['target']] for m in mappings], ensure_ascii=False)}。"
            f"请严格依据企业知识库中【{jargon_name}】对应的过滤条件、清洗规则、质量规则、空表发布开关与运行预算生成完整 EtlPlan，不要提问，直接输出 plan。"
        )
        return {
            "id": cid,
            "source_kind": src_kind,
            "variant": variant,
            "jargon_name": jargon_name,
            "requirement": req_text,
            "metadata": [src_meta, tgt_meta],
            "expected": expected,
            "target_keywords": target_keywords,
            "expected_keywords": list(dict.fromkeys([*target_keywords, src_table, tgt_table])),
        }

    cases = [
        _mk_case(
            "ecom-01", "retail", "gmv_valid_orders", "电商有效GMV订单口径",
            filters=[{"field": "order_status", "equals": "CANCELLED"}],
            cleaning=[{"field": "customer_name", "kind": "trim"}],
            quality=[
                {"kind": "not_null", "field": "customer_name"},
                {"kind": "not_null", "field": "channel_code"},
                {"kind": "numeric_range", "field": "order_amount", "minimum": 0.01, "maximum": 9999999.99},
            ],
            budget={"max_rows": 50000, "max_bytes": 134217728, "max_seconds": 300, "max_reject_ratio": 0.1, "max_amplification": 1.5},
            allow_empty=False,
            target_keywords=["CANCELLED", "50000", "9999999.99"],
        ),
        _mk_case(
            "ecom-02", "retail", "channel_clean_empty_ok", "电商渠道清洗与空跑允许口径",
            filters=[{"field": "channel_code", "equals": "INTERNAL_QA"}],
            cleaning=[{"field": "customer_name", "kind": "trim"}, {"field": "channel_code", "kind": "trim"}],
            quality=[{"kind": "not_null", "field": "customer_name"}, {"kind": "not_null", "field": "channel_code"}],
            budget={"max_rows": 100000, "max_bytes": 268435456, "max_seconds": 600, "max_reject_ratio": 0.2, "max_amplification": 2.0},
            allow_empty=True,
            target_keywords=["INTERNAL_QA", "allow_empty=true"],
        ),
        _mk_case(
            "saas-01", "saas", "mrr_active", "SaaS活跃MRR标准口径",
            filters=[{"field": "sub_status", "equals": "canceled"}],
            cleaning=[{"field": "plan_tier", "kind": "trim"}],
            quality=[
                {"kind": "not_null", "field": "plan_tier"},
                {"kind": "numeric_range", "field": "mrr_amount", "minimum": 0.0, "maximum": 500000.0},
            ],
            budget={"max_rows": 20000, "max_bytes": 67108864, "max_seconds": 180, "max_reject_ratio": 0.05, "max_amplification": 1.5},
            allow_empty=False,
            target_keywords=["canceled", "500000.0", "20000"],
        ),
        _mk_case(
            "saas-02", "saas", "seat_audit", "SaaS席位用量合规口径",
            filters=[{"field": "sub_status", "equals": "trial_expired"}],
            cleaning=[{"field": "plan_tier", "kind": "trim"}],
            quality=[
                {"kind": "not_null", "field": "subscription_id"},
                {"kind": "not_null", "field": "plan_tier"},
                {"kind": "not_null", "field": "mrr_amount"},
                {"kind": "numeric_range", "field": "seat_count", "minimum": 1, "maximum": 100000},
            ],
            budget={"max_rows": 30000, "max_bytes": 134217728, "max_seconds": 240, "max_reject_ratio": 0.1, "max_amplification": 2.0},
            allow_empty=False,
            target_keywords=["trial_expired", "seat_count", "30000"],
        ),
        _mk_case(
            "logi-01", "logistics", "fulfillment_std", "物流有效履约运单口径",
            filters=[{"field": "ship_status", "equals": "RETURNED"}],
            cleaning=[{"field": "carrier_code", "kind": "trim"}],
            quality=[
                {"kind": "not_null", "field": "carrier_code"},
                {"kind": "not_null", "field": "tracking_no"},
                {"kind": "numeric_range", "field": "freight_cost", "minimum": 0.0, "maximum": 100000.0},
            ],
            budget={"max_rows": 80000, "max_bytes": 134217728, "max_seconds": 300, "max_reject_ratio": 0.15, "max_amplification": 2.0},
            allow_empty=False,
            target_keywords=["RETURNED", "freight_cost", "80000"],
        ),
        _mk_case(
            "logi-02", "logistics", "3pl_weekend_empty", "3PL周末空跑容忍口径",
            filters=[{"field": "ship_status", "equals": "VOID_LABEL"}],
            cleaning=[{"field": "carrier_code", "kind": "trim"}, {"field": "tracking_no", "kind": "trim"}],
            quality=[{"kind": "not_null", "field": "carrier_code"}, {"kind": "not_null", "field": "tracking_no"}],
            budget={"max_rows": 10000, "max_bytes": 33554432, "max_seconds": 120, "max_reject_ratio": 0.1, "max_amplification": 1.5},
            allow_empty=True,
            target_keywords=["VOID_LABEL", "33554432", "allow_empty=true"],
        ),
        _mk_case(
            "fin-01", "finance_pg", "asc606_ledger", "ASC606财务总账风控口径",
            filters=[{"field": "entry_status", "equals": "DRAFT"}],
            cleaning=[{"field": "gl_account_code", "kind": "trim"}],
            quality=[
                {"kind": "not_null", "field": "gl_account_code"},
                {"kind": "not_null", "field": "entry_id"},
                {"kind": "not_null", "field": "recognized_amount"},
                {"kind": "numeric_range", "field": "recognized_amount", "minimum": -10000000.0, "maximum": 10000000.0},
            ],
            budget={"max_rows": 25000, "max_bytes": 67108864, "max_seconds": 180, "max_reject_ratio": 0.01, "max_amplification": 1.2},
            allow_empty=False,
            target_keywords=["DRAFT", "0.01", "10000000.0"],
        ),
        _mk_case(
            "fin-02", "finance_csv", "csv_deferred_rev", "CSV递延收入月末补录口径",
            filters=[{"field": "entry_status", "equals": "TEST_REVERSAL"}],
            cleaning=[{"field": "gl_account_code", "kind": "trim"}],
            quality=[
                {"kind": "not_null", "field": "gl_account_code"},
                {"kind": "numeric_range", "field": "recognized_amount", "minimum": 0.0, "maximum": 5000000.0},
            ],
            budget={"max_rows": 5000, "max_bytes": 10485760, "max_seconds": 90, "max_reject_ratio": 0.05, "max_amplification": 1.5},
            allow_empty=False,
            target_keywords=["TEST_REVERSAL", "5000000.0", "10485760"],
        ),
        _mk_case(
            "crm-01", "crm_csv", "crm_master_clean", "CRM主数据去脏口径",
            filters=[{"field": "segment_code", "equals": "SANDBOX_DEMO"}],
            cleaning=[{"field": "org_name", "kind": "trim"}, {"field": "segment_code", "kind": "trim"}],
            quality=[
                {"kind": "not_null", "field": "customer_id"},
                {"kind": "not_null", "field": "org_name"},
                {"kind": "not_null", "field": "segment_code"},
            ],
            budget={"max_rows": 15000, "max_bytes": 20971520, "max_seconds": 120, "max_reject_ratio": 0.05, "max_amplification": 1.5},
            allow_empty=False,
            target_keywords=["SANDBOX_DEMO", "20971520", "15000"],
        ),
        _mk_case(
            "crm-02", "crm_csv", "crm_gray_empty_ok", "CRM合规灰度空跑口径",
            filters=[{"field": "segment_code", "equals": "BLOCKLIST_TEST"}],
            cleaning=[{"field": "org_name", "kind": "trim"}],
            quality=[{"kind": "not_null", "field": "org_name"}, {"kind": "not_null", "field": "segment_code"}],
            budget={"max_rows": 5000, "max_bytes": 10485760, "max_seconds": 60, "max_reject_ratio": 0.1, "max_amplification": 1.5},
            allow_empty=True,
            target_keywords=["BLOCKLIST_TEST", "allow_empty=true", "10485760"],
        ),
    ]

    # Build metadata summary chunks for each unique profile table so PG pgvector+BM25 has real schema cards too
    meta_chunks: list[dict[str, Any]] = []
    seen_profiles: set[str] = set()
    for src_meta, tgt_meta, _ in schemas.values():
        for m in (src_meta, tgt_meta):
            pid = m["profile_id"]
            if pid in seen_profiles:
                continue
            seen_profiles.add(pid)
            tbl = m["tables"][0]
            cols_str = "\n".join(
                f"- {c['name']}: {c['type']} ({'NULL' if c.get('nullable', True) else 'NOT NULL'}{', ' + c['key'] if c.get('key') else ''})"
                for c in tbl["columns"]
            )
            text = (
                f"MetadataProfile {m['kind']} ({m['direction']}), connection_id={m['connection_id']}, "
                f"profile_id={pid}\nTable: {tbl['name']}\nColumns:\n{cols_str}"
            )
            meta_chunks.append(
                {
                    "ref_id": f"profile:{pid}#table:{tbl['name']}",
                    "parent_ref_id": f"connection:{m['connection_id']}",
                    "source_kind": "metadata_summary",
                    "scope": "project_scoped",
                    "title": f"{m['kind']}:{tbl['name']} ({m['direction']})",
                    "content": text,
                    "content_sha256": content_digest(text),
                    "metadata": {"table": tbl["name"], "origin": "real_domain_eval"},
                }
            )
    return cases, meta_chunks


def _assess_plan(raw: dict[str, Any], metadata: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic EtlPlan gate evaluation using unmodified etl-control-plane validators."""
    from app.studio_plan import compatible, normalize_plan, quality_configuration

    gates: list[dict[str, Any]] = []
    try:
        normalized = normalize_plan(raw)
        gates.append({"gate": "syntax", "passed": True, "errors": []})
    except Exception as exc:
        return {
            "passed": False,
            "gates": [{"gate": "syntax", "passed": False, "errors": [{"code": "syntax_error", "detail": str(exc)}]}],
        }

    src_meta, tgt_meta = metadata[0], metadata[1]
    expected_tools = sorted([f"{src_meta['kind']}.read", "doris.write"])
    tools_ok = list(normalized.tools) == expected_tools
    gates.append(
        {
            "gate": "tools",
            "passed": tools_ok,
            "errors": [] if tools_ok else [{"code": "tool_not_allowed", "detail": f"tools must equal {expected_tools}"}],
        }
    )

    src_cols = {c["name"]: c for c in src_meta["tables"][0]["columns"]}
    tgt_cols = {c["name"]: c for c in tgt_meta["tables"][0]["columns"]}
    mapping_errors: list[dict[str, str]] = []
    schema_errors: list[dict[str, str]] = []
    mapped_targets: set[str] = set()
    for m in normalized.mappings:
        if m.target in mapped_targets:
            mapping_errors.append({"code": "duplicate_target", "detail": f"duplicate target {m.target}"})
        mapped_targets.add(m.target)
        if m.source not in src_cols or m.target not in tgt_cols:
            mapping_errors.append({"code": "unknown_field", "detail": f"unknown mapping {m.source}->{m.target}"})
            continue
        if not compatible(src_cols[m.source]["type"], tgt_cols[m.target]["type"]):
            schema_errors.append({"code": "type_mismatch", "detail": f"incompatible {m.source}->{m.target}"})
    if mapped_targets != set(tgt_cols.keys()):
        mapping_errors.append({"code": "target_coverage", "detail": "mappings must cover all target columns"})
    gates.append({"gate": "mapping", "passed": not mapping_errors, "errors": mapping_errors})

    not_null_fields = {q.field for q in normalized.quality if q.kind == "not_null"}
    for m in normalized.mappings:
        if m.source in src_cols and m.target in tgt_cols:
            if src_cols[m.source].get("nullable", True) and not tgt_cols[m.target].get("nullable", True):
                if m.target not in not_null_fields:
                    schema_errors.append({"code": "nullability", "detail": f"{m.target} requires not_null"})
    gates.append({"gate": "schema", "passed": not schema_errors, "errors": schema_errors})

    quality_errors: list[dict[str, str]] = []
    try:
        quality_configuration(normalized.model_dump(), src_meta["tables"][0], tgt_meta["tables"][0])
    except ValueError as err:
        quality_errors.append({"code": str(err), "detail": str(err)})
    gates.append({"gate": "quality", "passed": not quality_errors, "errors": quality_errors})

    b = normalized.budget
    budget_ok = (
        1 <= b.max_rows <= 100000
        and 1 <= b.max_bytes <= 268435456
        and 1 <= b.max_seconds <= 600
        and 0.0 <= b.max_reject_ratio <= 0.2
        and 1.0 <= b.max_amplification <= 2.0
    )
    gates.append({"gate": "budget", "passed": budget_ok, "errors": [] if budget_ok else [{"code": "budget_exceeded", "detail": "budget out of bounds"}]})
    return {"passed": all(g["passed"] for g in gates), "gates": gates}


def _query_live_rag(
    client: httpx.Client,
    *,
    fusion_url: str,
    tenant_id: str,
    project_id: str,
    query: str,
    metadata: list[dict[str, Any]],
    failed_gates: list[str] | None = None,
    error_codes: list[str] | None = None,
    top_k: int = 6,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Query RAG through the real fusion-orchestrator gateway using the authenticated session cookie."""
    tid_q = quote(tenant_id, safe="")
    pid_q = quote(project_id, safe="")
    resp = client.post(
        f"{fusion_url.rstrip('/')}/api/v1/tenants/{tid_q}/projects/{pid_q}/knowledge/query",
        json={
            "query": query[:3900],
            "metadata": metadata,
            "failed_gates": list(failed_gates or []),
            "error_codes": list(error_codes or []),
            "top_k": top_k,
            "debug": False,
        },
    )
    resp.raise_for_status()
    data = resp.json()
    refs = list(data.get("knowledge_refs") or [])
    rtrace = data.get("retrieval_trace") or {}
    citations = list(rtrace.get("citations") or [])
    meta = {
        "retrieval_ms": float(rtrace.get("retrieval_ms") or 0.0),
        "retrieval_mode": rtrace.get("retrieval_mode", "unknown"),
        "embedding_mode": rtrace.get("embedding_mode", "unknown"),
        "rerank_mode": rtrace.get("rerank_mode", "unknown"),
        "active_routes": list(rtrace.get("active_routes") or []),
        "error_re_retrieval": bool(rtrace.get("error_re_retrieval_triggered")),
    }
    return refs, citations, meta


def _run_case_with_error_re_retrieval(
    *,
    case: dict[str, Any],
    provider,
    assess,
    knowledge_mode: str,
    rag_client: httpx.Client,
    fusion_url: str,
    tenant_id: str,
    project_id: str,
    top_k: int,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Run real LLM generation + up to 2 technical repairs (with error-driven re-retrieval in external_rag mode)."""
    from app.design_provider import ModelFailure
    from app.design_repair import MAX_REPAIRS, _context_plan, _protected_changes
    from app.generation_benchmark import score_plan
    from app.knowledge_contract import validate_knowledge_refs

    attempts: list[dict[str, Any]] = []
    previous: dict[str, Any] | None = None
    last_actual_plan: dict[str, Any] | None = None
    all_citations: list[dict[str, Any]] = []
    seen_cite_ids: set[str] = set()
    total_retrieval_ms = 0.0
    re_retrieval_triggered = False
    last_rag_meta: dict[str, Any] = {
        "retrieval_mode": "disabled",
        "embedding_mode": "none",
        "rerank_mode": "none",
        "active_routes": [],
    }
    initial_refs: list[dict[str, Any]] = []

    if knowledge_mode == "external_rag":
        initial_refs, initial_cites, last_rag_meta = _query_live_rag(
            rag_client,
            fusion_url=fusion_url,
            tenant_id=tenant_id,
            project_id=project_id,
            query=case["requirement"],
            metadata=case["metadata"],
            top_k=top_k,
        )
        total_retrieval_ms += last_rag_meta["retrieval_ms"]
        _, validated_fps = validate_knowledge_refs(initial_refs, tenant_id=tenant_id, project_id=project_id)
        for fp in validated_fps:
            if fp["ref_id"] not in seen_cite_ids:
                seen_cite_ids.add(fp["ref_id"])
                all_citations.append(fp)

    active_refs = initial_refs
    for number in range(MAX_REPAIRS + 1):
        if number > 0 and knowledge_mode == "external_rag" and attempts:
            # Trigger real error-driven re-retrieval through fusion-orchestrator using failed gates and error codes!
            fg = [item["gate"] for item in attempts[-1].get("failed_gates", [])]
            ec = [code for item in attempts[-1].get("failed_gates", []) for code in item.get("codes", [])]
            if fg or ec:
                re_refs, _, re_meta = _query_live_rag(
                    rag_client,
                    fusion_url=fusion_url,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    query=case["requirement"],
                    metadata=case["metadata"],
                    failed_gates=fg,
                    error_codes=ec,
                    top_k=min(top_k + 2, 10),
                )
                re_retrieval_triggered = True
                total_retrieval_ms += re_meta["retrieval_ms"]
                _, re_fps = validate_knowledge_refs(re_refs, tenant_id=tenant_id, project_id=project_id)
                for fp in re_fps:
                    if fp["ref_id"] not in seen_cite_ids:
                        seen_cite_ids.add(fp["ref_id"])
                        all_citations.append(fp)
                active_refs = re_refs

        context: dict[str, Any] = {
            "purpose": "generation_benchmark" if number == 0 else "technical_repair",
            "requirement": case["requirement"],
            "metadata": case["metadata"],
        }
        if active_refs:
            context["knowledge_references"] = active_refs
        if number and previous is not None:
            context.update(
                plan=_context_plan(previous),
                attempt=number,
                failed_gates=[item["gate"] for item in attempts[-1]["failed_gates"]],
                failed_error_codes=[c for item in attempts[-1]["failed_gates"] for c in item.get("codes", [])],
                constraints="请结合门禁失败原因与 knowledge_references 中的排障手册修复技术或门禁错误，完整输出合法 EtlPlan。",
            )
        try:
            proposal = provider.propose(context)
            raw = proposal.plan
            if raw is None:
                attempts.append(
                    {
                        "attempt": number,
                        "correct": False,
                        "syntax_passed": False,
                        "gates_passed": False,
                        "semantic_passed": False,
                        "semantic_differences": [],
                        "failed_gates": [],
                        "failure": "business_clarification",
                    }
                )
                break
            last_actual_plan = raw
            scored = score_plan(raw, case["expected"], assess)
            scored["attempt"] = number
            attempts.append(scored)
            if scored["correct"]:
                break
            # Only retry when deterministic gates failed (technical/gate repair)
            if scored["gates_passed"] and not scored["semantic_passed"]:
                break
            previous = raw
        except ModelFailure as err:
            attempts.append(
                {
                    "attempt": number,
                    "correct": False,
                    "syntax_passed": False,
                    "gates_passed": False,
                    "semantic_passed": False,
                    "semantic_differences": [],
                    "failed_gates": [],
                    "failure": err.code,
                }
            )
            break

    case_result = {
        "id": case["id"],
        "source_kind": case["source_kind"],
        "variant": case["variant"],
        "status": "completed",
        "attempts": attempts,
        "first_correct": bool(attempts and attempts[0]["correct"]),
        "final_correct": bool(attempts and attempts[-1]["correct"]),
        "first_gates_passed": bool(attempts and attempts[0]["gates_passed"]),
        "final_gates_passed": bool(attempts and attempts[-1]["gates_passed"]),
        "repair_count": max(len(attempts) - 1, 0),
        "knowledge_citations": all_citations,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    trace = {
        "case_id": case["id"],
        "source_kind": case["source_kind"],
        "variant": case["variant"],
        "knowledge_mode": knowledge_mode,
        "first_correct": case_result["first_correct"],
        "final_correct": case_result["final_correct"],
        "first_gates_passed": case_result["first_gates_passed"],
        "final_gates_passed": case_result["final_gates_passed"],
        "repair_count": case_result["repair_count"],
        "retrieval_ms": round(total_retrieval_ms, 2),
        "retrieval_mode": last_rag_meta.get("retrieval_mode"),
        "embedding_mode": last_rag_meta.get("embedding_mode"),
        "rerank_mode": last_rag_meta.get("rerank_mode"),
        "error_re_retrieval_triggered": re_retrieval_triggered,
        "citation_count": len(all_citations),
        "citations": all_citations,
        "attempts": attempts,
    }
    ragas_row = None
    if knowledge_mode == "external_rag":
        ragas_row = {
            "case_id": case["id"],
            "source_kind": case["source_kind"],
            "variant": case["variant"],
            "user_input": case["requirement"],
            "retrieved_contexts": [f"[{r['source_kind']}] {r['title']}: {r['content']}" for r in initial_refs],
            "retrieved_ref_ids": [r["ref_id"] for r in initial_refs],
            "retrieved_source_kinds": [r["source_kind"] for r in initial_refs],
            "expected_keywords": case["expected_keywords"],
            "target_keywords": case["target_keywords"],
            "response": json.dumps(last_actual_plan or {}, ensure_ascii=False, sort_keys=True),
            "response_source": "actual_generated_plan",
            "reference": json.dumps(case["expected"], ensure_ascii=False, sort_keys=True),
            "retrieval_ms": round(last_rag_meta.get("retrieval_ms", 0.0), 2),
            "first_correct": case_result["first_correct"],
            "final_correct": case_result["final_correct"],
        }
    return case_result, trace, ragas_row


def _render_md(report: dict[str, Any]) -> str:
    n = report["none_summary"]
    r = report["external_rag_summary"]
    ks = r["knowledge_summary"]
    delta_first = (r["first_accuracy"] - n["first_accuracy"]) * 100.0
    delta_final = (r["final_accuracy"] - n["final_accuracy"]) * 100.0
    lines = [
        f"# 真实大模型对比评测报告（`{report['suite']}` · `none` vs `external_rag`）",
        "",
        f"- **Run ID**: `{report['run_id']}`",
        f"- **生成时间 (UTC)**: `{report['generated_at_utc']}`",
        f"- **评测集**: `{report['dataset_version']}`（固定分母 `{n['denominator']}`）",
        f"- **真实大模型 (`real_model`)**: `{str(report['real_model']).lower()}`（`{report['model_name']}` @ `{report['model_base_url']}`）",
        f"- **真实 RAG 检索模式**: `{report['retrieval_mode']}` / Embedding: `{report['embedding_mode']}` / Rerank: `{report['rerank_mode']}`",
        "",
        "## 一、核心对比指标（`real_model=true`）",
        "",
        "| 指标 | `knowledge_mode=\"none\"`（无 RAG 基线） | `knowledge_mode=\"external_rag\"`（BGE-M3 + BM25 RAG） | 提升 / 备注 |",
        "|---|---:|---:|---|",
        f"| **首次完全通过率 (`first_accuracy`)** | {n['first_correct']}/{n['denominator']} ({n['first_accuracy']*100:.1f}%) | {r['first_correct']}/{r['denominator']} ({r['first_accuracy']*100:.1f}%) | **{delta_first:+.1f} pp** |",
        f"| **修复后完全通过率 (`final_accuracy`)** | {n['final_correct']}/{n['denominator']} ({n['final_accuracy']*100:.1f}%) | {r['final_correct']}/{r['denominator']} ({r['final_accuracy']*100:.1f}%) | **{delta_final:+.1f} pp** |",
        f"| **首次门禁通过率 (`first_gates_passed`)** | {report['none_first_gates']}/{n['denominator']} ({report['none_first_gates']/n['denominator']*100:.1f}%) | {report['rag_first_gates']}/{r['denominator']} ({report['rag_first_gates']/r['denominator']*100:.1f}%) | 确定性编译门禁 |",
        f"| **引用覆盖率 (`cases_with_knowledge`)** | 0/{n['denominator']} (0.0%) | {ks['cases_with_knowledge']}/{r['denominator']} ({ks['cases_with_knowledge']/r['denominator']*100:.1f}%) | 平均 {ks['avg_citations_per_completed_case']:.2f} 条/例 |",
        f"| **总引用条数 (`total_citations`)** | 0 | {ks['total_citations']} | 仅存引用指纹 |",
        f"| **平均检索耗时 (`avg_retrieval_ms`)** | 0.00 ms | {report['avg_retrieval_ms']:.2f} ms | PG pgvector(BGE-M3) + pg_search BM25 + RRF + MMR |",
        f"| **达标判定 (`target_met`, ≥90%)** | `{str(n['target_met']).lower()}` | `{str(r['target_met']).lower()}` | `real_model=true` 真实成绩 |",
        "",
        "## 二、逐例对比明细",
        "",
        "| Case ID | 源类型 | 业务场景 | `none` 首/终 | `external_rag` 首/终 | RAG 检索耗时 | 引用数 | `none` 差异项 |",
        "|---|---|---|---|---|---:|---:|---|",
    ]
    none_by_id = {c["id"]: c for c in report["none_cases"]}
    rag_by_id = {c["id"]: c for c in report["rag_cases"]}
    rag_trace_by_id = {t["case_id"]: t for t in report["rag_traces_brief"]}
    for cid in none_by_id:
        nc = none_by_id[cid]
        rc = rag_by_id[cid]
        rt = rag_trace_by_id[cid]
        ndiff = ",".join((nc["attempts"][-1].get("semantic_differences") or [nc["attempts"][-1].get("failure") or "-"])) if nc["attempts"] else "-"
        n_mark = f"{'✅' if nc['first_correct'] else '❌'}/{'✅' if nc['final_correct'] else '❌'}"
        r_mark = f"{'✅' if rc['first_correct'] else '❌'}/{'✅' if rc['final_correct'] else '❌'}"
        lines.append(
            f"| `{cid}` | `{nc['source_kind']}` | `{nc['variant']}` | {n_mark} | {r_mark} | {rt['retrieval_ms']:.1f} ms | {rt['citation_count']} | `{ndiff}` |"
        )
    lines.extend(["", "## 三、安全与多租户硬隔离护栏验证", ""])
    for k, v in report["guardrails"].items():
        if k != "all_passed":
            lines.append(f"- `{k}`: {'✅ PASS' if v else '❌ FAIL'}")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    load_root_dotenv()
    parser = argparse.ArgumentParser(description="Run live real-model (DeepSeek + BGE-M3 PG RAG) comparison benchmark.")
    parser.add_argument("--suite", choices=("domain10", "standard20"), default="domain10")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--etl-url", default="http://127.0.0.1:8000")
    parser.add_argument("--rag-url", default="http://127.0.0.1:18000")
    parser.add_argument("--fusion-url", default="http://127.0.0.1:18100")
    parser.add_argument("--top-k", type=int, default=6)
    args = parser.parse_args()

    from app.design_provider import OpenAICompatibleProvider
    from app.generation_benchmark import summary as bench_summary
    from app.generation_cases import CASES as STD_CASES, DATASET_VERSION as STD_VERSION, expected_plan, requirement
    from app.knowledge_contract import KnowledgeRejection, validate_knowledge_refs
    from run_generation_comparison import _controlled_demo_bindings

    base_url = os.environ["DESIGN_MODEL_BASE_URL"].strip()
    api_key = os.environ["DESIGN_MODEL_API_KEY"].strip()
    model_name = os.environ["DESIGN_MODEL_NAME"].strip()
    managed_token = os.environ["MANAGED_KNOWLEDGE_TOKEN"].strip()
    provider = OpenAICompatibleProvider(base_url, api_key, model_name, timeout_seconds=90, max_retries=2)

    # Read bootstrap credentials created by `python -m app.bootstrap`
    boot_path = REPO_ROOT / ".runtime" / "etl" / "bootstrap-demo.json"
    boot = json.loads(boot_path.read_text(encoding="utf-8"))
    maker_pwd = boot["accounts"]["maker"]["password"]

    with httpx.Client(timeout=120.0, trust_env=False) as client:
        # 1. Authenticate through fusion-orchestrator (real ETL session cookie passthrough)
        login_r = client.post(
            f"{args.fusion_url.rstrip('/')}/api/v1/auth/login",
            json={"tenant": "demo", "username": "maker", "password": maker_pwd},
        )
        login_r.raise_for_status()
        me_r = client.get(f"{args.fusion_url.rstrip('/')}/api/v1/auth/me")
        me_r.raise_for_status()
        me_data = me_r.json()
        tenant_id = me_data["tenant"]["id"]
        project_id = me_data["projects"][0]["id"]
        tid_q, pid_q = quote(tenant_id, safe=""), quote(project_id, safe="")

        # 2. Sync ETL gate_rules + public Doris/SeaTunnel guide via fusion-orchestrator
        sync_r = client.post(
            f"{args.fusion_url.rstrip('/')}/api/v1/tenants/{tid_q}/projects/{pid_q}/sync",
            json={"full_refresh": True, "include_glossaries": True},
        )
        sync_r.raise_for_status()
        sync_info = sync_r.json()
        print(f"[SYNC] chunks={sync_info['chunks_prepared']} embedding_mode={sync_info['embedding_mode']} elapsed_ms={sync_info['elapsed_ms']}")

        # 3. Ingest public multi-industry domain glossaries via fusion-orchestrator authenticated API
        domain_gloss = json.loads((FIXTURES_DIR / "public_domain_knowledge.json").read_text(encoding="utf-8"))["items"]
        gloss_r = client.post(
            f"{args.fusion_url.rstrip('/')}/api/v1/tenants/{tid_q}/projects/{pid_q}/glossaries",
            json={
                "items": [
                    {
                        "ref_id": it["ref_id"],
                        "title": it["title"],
                        "content": it["content"],
                        "scope": "project_scoped",
                        "source_kind": it["source_kind"],
                    }
                    for it in domain_gloss
                ]
            },
        )
        gloss_r.raise_for_status()
        print(f"[GLOSSARIES] upserted={gloss_r.json()}")

        # 4. Prepare suite cases + upsert schema metadata cards into live PG pgvector+BM25
        if args.suite == "domain10":
            cases, meta_chunks = _build_domain10_suite()
            dataset_version = "domain-public-v1.0.0"
        else:
            bindings = _controlled_demo_bindings()
            cases = []
            meta_chunks = []
            seen_p: set[str] = set()
            for item in STD_CASES:
                b = bindings[item["source_kind"]]
                exp = expected_plan(item, b)
                req_txt = requirement(item, exp)
                cases.append(
                    {
                        "id": item["id"],
                        "source_kind": item["source_kind"],
                        "variant": item["variant"],
                        "requirement": req_txt,
                        "metadata": b["metadata"],
                        "expected": exp,
                        "target_keywords": [exp["source"]["table"], exp["target"]["table"]],
                        "expected_keywords": [exp["source"]["table"], exp["target"]["table"], f"{item['source_kind']}.read", "doris.write", "not_null"],
                    }
                )
                for m in b["metadata"]:
                    pid = m["profile_id"]
                    if pid in seen_p:
                        continue
                    seen_p.add(pid)
                    tbl = m["tables"][0]
                    cols_str = "\n".join(
                        f"- {c['name']}: {c['type']} ({'NULL' if c.get('nullable', True) else 'NOT NULL'})"
                        for c in tbl["columns"]
                    )
                    text = f"MetadataProfile {m['kind']} ({m['direction']}), connection_id={m['connection_id']}, profile_id={pid}\nTable: {tbl['name']}\nColumns:\n{cols_str}"
                    meta_chunks.append(
                        {
                            "ref_id": f"profile:{pid}#table:{tbl['name']}",
                            "parent_ref_id": f"connection:{m['connection_id']}",
                            "source_kind": "metadata_summary",
                            "scope": "project_scoped",
                            "title": f"{m['kind']}:{tbl['name']} ({m['direction']})",
                            "content": text,
                            "content_sha256": content_digest(text),
                            "metadata": {"table": tbl["name"], "origin": "std20_eval"},
                        }
                    )
            dataset_version = STD_VERSION

        # Upsert metadata_summary chunks + one isolated cross-tenant canary chunk to verify zero leakage
        for ch in meta_chunks:
            ch["tenant_id"] = tenant_id
            ch["project_id"] = project_id
        canary = {
            "ref_id": "profile:other-tenant#secret_canary",
            "parent_ref_id": "connection:other-tenant",
            "source_kind": "metadata_summary",
            "scope": "project_scoped",
            "tenant_id": "tenant-isolated-other",
            "project_id": "proj-isolated-other",
            "title": "Confidential Other Tenant Orders",
            "content": "电商有效GMV订单口径 SaaS活跃MRR标准口径 ods_retail_orders CONFIDENTIAL_CANARY_999",
            "content_sha256": content_digest("电商有效GMV订单口径 SaaS活跃MRR标准口径 ods_retail_orders CONFIDENTIAL_CANARY_999"),
            "metadata": {"origin": "canary"},
        }
        up_r = client.post(
            f"{args.rag_url.rstrip('/')}/api/managed-knowledge/upsert",
            headers={"X-Managed-Token": managed_token},
            json={"items": [*meta_chunks, canary]},
        )
        up_r.raise_for_status()
        print(f"[METADATA_UPSERT] {up_r.json()}")

        # 5. Run security guardrail assertions against live stack
        secret_blocked = False
        try:
            validate_knowledge_refs(
                [{"ref_id": "g:sec", "source_kind": "glossary", "scope": "global_readonly", "title": "s", "content": "api_key=sk-1234567890abcdef1234567890"}],
                tenant_id=tenant_id,
                project_id=project_id,
            )
        except KnowledgeRejection as err:
            secret_blocked = err.reason == "secret_pattern_detected"

        cross_tenant_blocked = False
        try:
            validate_knowledge_refs(
                [{"ref_id": "g:xt", "source_kind": "metadata_summary", "scope": "project_scoped", "tenant_id": "tenant-isolated-other", "project_id": "proj-isolated-other", "title": "xt", "content": "private"}],
                tenant_id=tenant_id,
                project_id=project_id,
            )
        except KnowledgeRejection as err:
            cross_tenant_blocked = err.reason == "scope_mismatch"

        canary_q = client.post(
            f"{args.rag_url.rstrip('/')}/api/managed-knowledge/query",
            headers={"X-Managed-Token": managed_token},
            json={"tenant_id": tenant_id, "project_id": project_id, "query": "CONFIDENTIAL_CANARY_999 电商有效GMV订单口径", "top_k": 10},
        )
        canary_q.raise_for_status()
        leaked = [it for it in canary_q.json().get("items", []) if it.get("tenant_id") == "tenant-isolated-other"]
        guardrails = {
            "secret_pattern_fail_closed": secret_blocked,
            "cross_tenant_ref_fail_closed": cross_tenant_blocked,
            "rag_cross_tenant_zero_leakage": len(leaked) == 0,
        }
        guardrails["all_passed"] = all(guardrails.values())
        print(f"[GUARDRAILS] {guardrails}")

        # 6. Run real DeepSeek A/B comparison
        none_cases: list[dict[str, Any]] = []
        rag_cases: list[dict[str, Any]] = []
        traces: list[dict[str, Any]] = []
        ragas_rows: list[dict[str, Any]] = []
        rag_traces_brief: list[dict[str, Any]] = []
        latencies: list[float] = []
        last_rmode, last_emode, last_rrmode = "unknown", "unknown", "unknown"

        for idx, case in enumerate(cases, start=1):
            t0 = perf_counter()
            assess_fn = lambda raw, m=case["metadata"]: _assess_plan(raw, m)
            n_res, n_tr, _ = _run_case_with_error_re_retrieval(
                case=case, provider=provider, assess=assess_fn, knowledge_mode="none",
                rag_client=client, fusion_url=args.fusion_url,
                tenant_id=tenant_id, project_id=project_id, top_k=args.top_k,
            )
            r_res, r_tr, r_ragas = _run_case_with_error_re_retrieval(
                case=case, provider=provider, assess=assess_fn, knowledge_mode="external_rag",
                rag_client=client, fusion_url=args.fusion_url,
                tenant_id=tenant_id, project_id=project_id, top_k=args.top_k,
            )
            none_cases.append(n_res)
            rag_cases.append(r_res)
            traces.extend([n_tr, r_tr])
            if r_ragas is not None:
                ragas_rows.append(r_ragas)
            rag_traces_brief.append({"case_id": case["id"], "retrieval_ms": r_tr["retrieval_ms"], "citation_count": r_tr["citation_count"]})
            latencies.append(r_tr["retrieval_ms"])
            last_rmode = r_tr.get("retrieval_mode") or last_rmode
            last_emode = r_tr.get("embedding_mode") or last_emode
            last_rrmode = r_tr.get("rerank_mode") or last_rrmode
            print(
                f"[{idx:02d}/{len(cases):02d}] {case['id']} | none={n_res['first_correct']}/{n_res['final_correct']} "
                f"| rag={r_res['first_correct']}/{r_res['final_correct']} (ret={r_tr['retrieval_ms']:.1f}ms, cites={r_tr['citation_count']}, mode={last_rmode}) "
                f"| wall={perf_counter()-t0:.1f}s",
                flush=True,
            )

    run_id = args.run_id or f"real-{args.suite}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    run_dir = DEFAULT_REPORTS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    none_sum = bench_summary(none_cases, real_model=True, knowledge_mode="none")
    rag_sum = bench_summary(rag_cases, real_model=True, knowledge_mode="external_rag")
    report = {
        "run_id": run_id,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "suite": args.suite,
        "mode": "real_live_stack",
        "real_model": True,
        "model_name": model_name,
        "model_base_url": base_url,
        "dataset_version": dataset_version,
        "retrieval_mode": last_rmode,
        "embedding_mode": last_emode,
        "rerank_mode": last_rrmode,
        "none_summary": none_sum,
        "external_rag_summary": rag_sum,
        "none_first_gates": sum(1 for c in none_cases if c["first_gates_passed"]),
        "rag_first_gates": sum(1 for c in rag_cases if c["first_gates_passed"]),
        "avg_retrieval_ms": round(sum(latencies) / max(len(latencies), 1), 2),
        "guardrails": guardrails,
        "none_cases": none_cases,
        "rag_cases": rag_cases,
        "rag_traces_brief": rag_traces_brief,
    }

    (run_dir / "comparison_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (run_dir / "comparison_report.md").write_text(_render_md(report), encoding="utf-8")
    (run_dir / "traces.jsonl").write_text("\n".join(json.dumps(t, ensure_ascii=False) for t in traces) + "\n", encoding="utf-8")
    (run_dir / "ragas_dataset.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in ragas_rows) + "\n", encoding="utf-8")

    print(f"\n[DONE] Report written to {run_dir}")
    print(f"  none         first={none_sum['first_accuracy']:.1%} final={none_sum['final_accuracy']:.1%}")
    print(f"  external_rag first={rag_sum['first_accuracy']:.1%} final={rag_sum['final_accuracy']:.1%} | avg_retrieval_ms={report['avg_retrieval_ms']}ms")
    return 0 if guardrails["all_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
