"""Domain-aware RAG retrieval, error-code re-retrieval, and retrieval_trace assembly."""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import re
from typing import Any

from fastapi import HTTPException

from .clients import ProjectContext, RagKnowledgeClient, UpstreamClientError
from .config import Settings
from .contract import assemble_knowledge_refs

logger = logging.getLogger(__name__)

_IDENT_EXTRACT_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_.-]{2,48})(?![A-Za-z0-9_])")
_BRACKETED_TERM_RE = re.compile(r"[【「『]([^】」』\r\n]{2,36})[】」』]")

_GATE_TO_ERROR_HINTS: dict[str, list[str]] = {
    "resources": ["resource_rejected"],
    "tools": ["tool_not_allowed"],
    "budget": ["budget_exceeded"],
    "mapping": ["duplicate_target", "target_coverage", "unknown_field"],
    "schema": ["type_mismatch", "nullability", "unknown_field"],
    "quality": ["quality_invalid", "nullability", "unsupported_cleaning", "unsupported_filter"],
    "current_dimension": ["current_dimension_requires_incremental"],
    "incremental": ["incremental_source_unverified", "current_dimension_requires_incremental"],
}

_OVERFETCH_MARGIN = 6


@dataclass(frozen=True)
class RetrievalInput:
    """Strongly typed input for KnowledgeRetrievalService."""

    tenant_id: str
    project_id: str
    phase: str
    requirement: str
    metadata: list[dict[str, Any]] = field(default_factory=list)
    answer: str = ""
    conversation_notes: str = ""
    candidate_plan: dict[str, Any] | None = None
    error_details: tuple[str, ...] = ()
    failed_gates: tuple[str, ...] = ()
    error_codes: tuple[str, ...] = ()
    top_k: int | None = None
    debug: bool = False
    request_id: str | None = None

    @classmethod
    def from_context(
        cls,
        ctx: ProjectContext,
        *,
        phase: str,
        requirement: str,
        metadata: list[dict[str, Any]] | None = None,
        answer: str = "",
        conversation_notes: str = "",
        candidate_plan: dict[str, Any] | None = None,
        error_details: tuple[str, ...] = (),
        failed_gates: tuple[str, ...] = (),
        error_codes: tuple[str, ...] = (),
        top_k: int | None = None,
        debug: bool = False,
    ) -> "RetrievalInput":
        return cls(
            tenant_id=ctx.tenant_id,
            project_id=ctx.project_id,
            phase=phase,
            requirement=requirement,
            metadata=list(metadata or []),
            answer=answer,
            conversation_notes=conversation_notes,
            candidate_plan=candidate_plan,
            error_details=error_details,
            failed_gates=failed_gates,
            error_codes=error_codes,
            top_k=top_k,
            debug=debug,
            request_id=ctx.request_id,
        )


@dataclass(frozen=True)
class _PreparedQuery:
    payload: dict[str, Any]
    failed_gates: tuple[str, ...]
    error_codes: tuple[str, ...]
    error_re_retrieval: bool
    exact_terms: tuple[str, ...]
    max_refs: int


def extract_exact_terms(
    *,
    requirement: str,
    metadata: list[dict[str, Any]] | None = None,
    extra_text: str = "",
    candidate_plan: dict[str, Any] | None = None,
) -> list[str]:
    """Extract SQL table/column names, bracketed business terms, and identifiers for precision recall."""
    terms: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        cleaned = term.strip()
        if not cleaned or len(cleaned) < 2:
            return
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            terms.append(cleaned)

    combined_text = f"{requirement}\n{extra_text}"
    for match in _BRACKETED_TERM_RE.findall(combined_text):
        add(match)

    for entry in metadata or []:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("table"), str):
            add(entry["table"])
        if isinstance(entry.get("kind"), str):
            add(entry["kind"])
        for tbl in entry.get("tables") or []:
            if isinstance(tbl, dict):
                if isinstance(tbl.get("name"), str):
                    add(tbl["name"])
                for col in tbl.get("columns") or []:
                    if isinstance(col, dict) and isinstance(col.get("name"), str):
                        add(col["name"])

    if isinstance(candidate_plan, dict):
        for side in ("source", "target"):
            asset = candidate_plan.get(side)
            if isinstance(asset, dict) and isinstance(asset.get("table"), str):
                add(asset["table"])
        for mapping in candidate_plan.get("mappings") or []:
            if isinstance(mapping, dict):
                if isinstance(mapping.get("source"), str):
                    add(mapping["source"])
                if isinstance(mapping.get("target"), str):
                    add(mapping["target"])
        for list_key in ("filters", "cleaning", "quality"):
            for rule in candidate_plan.get(list_key) or []:
                if isinstance(rule, dict) and isinstance(rule.get("field"), str):
                    add(rule["field"])

    for token in _IDENT_EXTRACT_RE.findall(combined_text):
        cleaned_tok = token.strip(".-")
        if len(cleaned_tok) < 3:
            continue
        if cleaned_tok.lower() in {"select", "from", "where", "true", "false", "null", "none", "json"}:
            continue
        add(cleaned_tok)

    return terms[:48]


def extract_conversation_answers(history: Any) -> str:
    """Collect prior user clarification answers from multi-turn Studio conversation history."""
    if not isinstance(history, list):
        return ""
    notes: list[str] = []
    for item in history:
        if isinstance(item, str) and item.strip():
            notes.append(item.strip())
        elif isinstance(item, dict):
            role = str(item.get("role") or item.get("kind") or "").lower()
            if "answer" in item and isinstance(item["answer"], str) and item["answer"].strip():
                notes.append(item["answer"].strip())
            elif role in ("user", "human", "answer") and isinstance(item.get("content"), str) and item["content"].strip():
                notes.append(item["content"].strip())
    return "；".join(notes[-6:])[:1000]


def extract_gate_error_details(assessment: dict[str, Any] | None) -> tuple[str, ...]:
    """Extract concise diagnostic messages from failed gate errors to enrich repair queries."""
    if not isinstance(assessment, dict):
        return ()
    details: list[str] = []
    for gate in assessment.get("gates") or []:
        if not isinstance(gate, dict) or gate.get("passed", True):
            continue
        for err in gate.get("errors") or []:
            if isinstance(err, dict):
                detail = str(err.get("detail") or "").strip()
                if detail and detail not in details:
                    details.append(detail[:160])
    return tuple(details[:8])


def extract_failed_gates_and_errors(assessment: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """Parse ETL deterministic gate assessment into failed gate names and error codes."""
    if not isinstance(assessment, dict):
        return [], []
    failed_gates: list[str] = []
    error_codes: list[str] = []
    for gate in assessment.get("gates") or []:
        if not isinstance(gate, dict) or gate.get("passed", True):
            continue
        gate_name = str(gate.get("gate") or "").strip()
        if gate_name and gate_name not in failed_gates:
            failed_gates.append(gate_name)
        found_for_gate = False
        for err in gate.get("errors") or []:
            if isinstance(err, dict):
                code = str(err.get("code") or "").strip()
                if code:
                    found_for_gate = True
                    if code not in error_codes:
                        error_codes.append(code)
        if not found_for_gate and gate_name in _GATE_TO_ERROR_HINTS:
            for hint in _GATE_TO_ERROR_HINTS[gate_name]:
                if hint not in error_codes:
                    error_codes.append(hint)
    return failed_gates, error_codes


def build_retrieval_trace(
    *,
    phase: str,
    retrieval_ms: float = 0.0,
    retrieval_mode: str = "disabled",
    embedding_mode: str = "none",
    rerank_mode: str = "none",
    active_routes: list[str] | None = None,
    candidate_pool_size: int = 0,
    error_re_retrieval: bool = False,
    failed_gates: list[str] | tuple[str, ...] = (),
    error_codes: list[str] | tuple[str, ...] = (),
    matched_count: int = 0,
    injected_count: int = 0,
    dropped_count: int = 0,
    source_kind_counts: dict[str, int] | None = None,
    citations: list[dict[str, Any]] | None = None,
    degraded_fallback: bool = False,
    degraded_reason: str | None = None,
    debug: bool = False,
    exact_terms: list[str] | tuple[str, ...] = (),
    dropped: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Single source of truth for retrieval_trace structure across active, degraded, and disabled paths."""
    trace: dict[str, Any] = {
        "phase": phase,
        "retrieval_ms": retrieval_ms,
        "retrieval_mode": retrieval_mode,
        "embedding_mode": embedding_mode,
        "rerank_mode": rerank_mode,
        "active_routes": list(active_routes or []),
        "candidate_pool_size": candidate_pool_size,
        "error_re_retrieval_triggered": error_re_retrieval,
        "failed_gates": list(failed_gates),
        "error_codes": list(error_codes),
        "matched_count": matched_count,
        "injected_count": injected_count,
        "dropped_count": dropped_count,
        "source_kind_counts": dict(source_kind_counts or {}),
        "citations": list(citations or []),
        "degraded_fallback": degraded_fallback,
    }
    if degraded_reason is not None:
        trace["degraded_reason"] = degraded_reason
    if debug:
        trace["exact_terms_used"] = list(exact_terms)[:16]
        trace["dropped"] = list(dropped or [])
    return trace


class KnowledgeRetrievalService:
    def __init__(self, settings: Settings, rag_client: RagKnowledgeClient):
        self.settings = settings
        self.rag_client = rag_client

    def _prepare_query(self, req: RetrievalInput) -> _PreparedQuery:
        failed_gates = tuple(dict.fromkeys(req.failed_gates))
        error_codes = tuple(dict.fromkeys(req.error_codes))
        error_re_retrieval = bool(req.phase == "repair" and (failed_gates or error_codes))

        extra_parts = [req.conversation_notes, req.answer, *req.error_details]
        exact_terms = tuple(
            extract_exact_terms(
                requirement=req.requirement,
                metadata=req.metadata,
                extra_text="\n".join(p for p in extra_parts if p),
                candidate_plan=req.candidate_plan,
            )
        )
        query_parts = [req.requirement]
        if req.conversation_notes:
            query_parts.append(f"历史澄清：{req.conversation_notes}")
        if req.answer:
            query_parts.append(f"澄清补充：{req.answer}")
        if error_re_retrieval:
            err_line = f"校验未通过 failed_gates={','.join(failed_gates)} error_codes={','.join(error_codes)}"
            if req.error_details:
                err_line += f" details={' ; '.join(req.error_details[:4])}"
            query_parts.append(err_line)
        query_text = "\n".join(part for part in query_parts if part).strip()[:3900]

        requested_top_k = req.top_k or (
            self.settings.fusion_repair_top_k if error_re_retrieval else self.settings.fusion_default_top_k
        )
        max_refs = min(requested_top_k, self.settings.fusion_max_refs)
        overfetch_top_k = min(max_refs + _OVERFETCH_MARGIN, 24)

        source_kind_boosts: dict[str, float] = {}
        if error_re_retrieval:
            source_kind_boosts = {
                "error_playbook": 1.6,
                "engine_rule": 1.25,
                "metadata_summary": 1.15,
            }
        elif req.phase == "resume":
            source_kind_boosts = {
                "glossary": 1.2,
                "metadata_summary": 1.2,
                "engine_rule": 1.15,
                "frozen_version_example": 1.15,
            }
        elif req.phase in ("design", "benchmark"):
            source_kind_boosts = {
                "glossary": 1.2,
                "metadata_summary": 1.2,
                "engine_rule": 1.15,
                "frozen_version_example": 1.1,
            }

        payload = {
            "tenant_id": req.tenant_id,
            "project_id": req.project_id,
            "query": query_text,
            "top_k": overfetch_top_k,
            "exact_terms": list(exact_terms),
            "error_codes": list(error_codes),
            "source_kind_boosts": source_kind_boosts,
        }
        return _PreparedQuery(
            payload=payload,
            failed_gates=failed_gates,
            error_codes=error_codes,
            error_re_retrieval=error_re_retrieval,
            exact_terms=exact_terms,
            max_refs=max_refs,
        )

    def _finalize(
        self,
        req: RetrievalInput,
        prepared: _PreparedQuery,
        rag_result: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        raw_hits = list(rag_result.get("items") or [])
        floor_categories = (
            ("error_playbook", "engine_rule", "metadata_summary")
            if prepared.error_re_retrieval
            else ("metadata_summary", "glossary", "engine_rule")
        )
        knowledge_refs, citations, dropped = assemble_knowledge_refs(
            raw_hits,
            tenant_id=req.tenant_id,
            project_id=req.project_id,
            max_refs=prepared.max_refs,
            max_content_chars=self.settings.fusion_max_content_chars,
            category_balance=self.settings.fusion_category_balance_enabled,
            floor_categories=floor_categories,
        )

        source_kind_counts: dict[str, int] = {}
        for c in citations:
            kind = c["source_kind"]
            source_kind_counts[kind] = source_kind_counts.get(kind, 0) + 1

        trace = build_retrieval_trace(
            phase=req.phase,
            retrieval_ms=rag_result.get("retrieval_ms", 0.0),
            retrieval_mode=rag_result.get("retrieval_mode", "unknown"),
            embedding_mode=rag_result.get("embedding_mode", "unknown"),
            rerank_mode=rag_result.get("rerank_mode", "unknown"),
            active_routes=list(rag_result.get("active_routes") or []),
            candidate_pool_size=rag_result.get("candidate_pool_size", 0),
            error_re_retrieval=prepared.error_re_retrieval,
            failed_gates=prepared.failed_gates,
            error_codes=prepared.error_codes,
            matched_count=len(raw_hits),
            injected_count=len(knowledge_refs),
            dropped_count=len(dropped),
            source_kind_counts=source_kind_counts,
            citations=citations,
            degraded_fallback=False,
            debug=req.debug,
            exact_terms=prepared.exact_terms,
            dropped=dropped,
        )
        return knowledge_refs, trace

    def _degrade(
        self,
        req: RetrievalInput,
        prepared: _PreparedQuery,
        exc: HTTPException,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        logger.warning(
            "rag_retrieve degraded_fallback request_id=%s tenant=%s project=%s status=%s",
            req.request_id or "",
            req.tenant_id,
            req.project_id,
            exc.status_code,
        )
        return [], build_retrieval_trace(
            phase=req.phase,
            retrieval_mode="degraded_fallback",
            error_re_retrieval=prepared.error_re_retrieval,
            failed_gates=prepared.failed_gates,
            error_codes=prepared.error_codes,
            degraded_fallback=True,
            degraded_reason=f"rag_unavailable_{exc.status_code}",
            debug=req.debug,
            exact_terms=prepared.exact_terms,
        )

    def _can_fail_open(self, exc: HTTPException) -> bool:
        if not self.settings.fusion_rag_fail_open_on_timeout:
            return False
        # Auth/validation/client errors (4xx) remain strictly fail-closed.
        return isinstance(exc, UpstreamClientError) or exc.status_code in (502, 503, 504)

    async def aretrieve(self, req: RetrievalInput) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        prepared = self._prepare_query(req)
        try:
            rag_result = await self.rag_client.aquery(prepared.payload, request_id=req.request_id)
        except HTTPException as exc:
            if self._can_fail_open(exc):
                return self._degrade(req, prepared, exc)
            raise
        return self._finalize(req, prepared, rag_result)

    def retrieve(self, req: RetrievalInput) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        prepared = self._prepare_query(req)
        try:
            rag_result = self.rag_client.query(prepared.payload)
        except HTTPException as exc:
            if self._can_fail_open(exc):
                return self._degrade(req, prepared, exc)
            raise
        return self._finalize(req, prepared, rag_result)

    def retrieve_for_etl(
        self,
        *,
        tenant_id: str,
        project_id: str,
        phase: str,
        requirement: str,
        metadata: list[dict[str, Any]] | None = None,
        answer: str = "",
        assessment: dict[str, Any] | None = None,
        top_k: int | None = None,
        debug: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Backward-compatible wrapper for sync callers (e.g., evals)."""
        failed_gates, error_codes = extract_failed_gates_and_errors(assessment)
        return self.retrieve(
            RetrievalInput(
                tenant_id=tenant_id,
                project_id=project_id,
                phase=phase,
                requirement=requirement,
                metadata=list(metadata or []),
                answer=answer,
                failed_gates=tuple(failed_gates),
                error_codes=tuple(error_codes),
                top_k=top_k,
                debug=debug,
            )
        )
