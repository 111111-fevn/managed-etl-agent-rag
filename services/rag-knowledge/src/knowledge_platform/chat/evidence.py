"""Answer sufficiency rules and citation reads that stay independent of fusion ranking.

Sufficiency never reads the fused RRF score: a fused score is a rank blend, not a
probability, and in a single-chunk corpus it is identical for related and unrelated
questions. The rules below only use the question text, the authorized evidence text and
the raw per-route scores recorded as observations.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from importlib import import_module
from typing import Any

from psycopg import Connection

from ..knowledge.access import read_predicate

retrieval = import_module("app.modules.4_retrievalAndFusion")
EvidenceIdentity = retrieval.EvidenceIdentity

SUFFICIENCY_VERSION = "evidence-sufficiency-v2"

# Generic interrogatives and generic action verbs carry no subject, so they are stripped
# before question terms are derived. Domain words (清洁, 告警, 保修) are never stripped.
STOP_TERMS = (
    "是什么", "有没有", "为什么", "为何", "如何", "怎么", "怎样", "是否", "何时", "多少",
    "哪里", "哪个", "哪些", "一下", "请问", "处理", "解决", "操作", "设置", "配置",
    "说明", "介绍", "可以", "应该", "需要", "吗", "呢", "的", "了",
)
# A span that only states the material does not cover the asked subject is not an answer.
DISCLAIMERS = ("未包含", "未规定", "不包括", "不涉及", "尚未", "暂无", "无相关", "未提供", "未涵盖")

_ASCII_TERM = re.compile(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_SENTENCE = re.compile(r"[^。！？!?\n\r;；]+[。！？!?;；]?")


@dataclass(frozen=True)
class SufficiencyPolicy:
    """Versioned rule set; thresholds are frozen against a fixed evaluation corpus."""

    version: str = SUFFICIENCY_VERSION
    min_authorized_evidence: int = 1
    question_coverage: float = 0.6
    stop_terms: tuple[str, ...] = STOP_TERMS
    disclaimers: tuple[str, ...] = DISCLAIMERS

    def parameters(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "min_authorized_evidence": self.min_authorized_evidence,
            "question_coverage": self.question_coverage,
            "stop_terms": list(self.stop_terms),
            "disclaimers": list(self.disclaimers),
        }


@dataclass(frozen=True)
class EvidenceSelection:
    identity: Any
    snapshot_id: str
    scheme_identity: str | None
    source: dict[str, Any]
    text: str
    span: tuple[int, int]
    coverage: float
    semantic_support: float | None
    lexical_support: float | None
    disclaimer: bool


@dataclass(frozen=True)
class EvidenceDecision:
    sufficient: bool
    evaluation_version: str
    reasons: tuple[str, ...]
    observations: dict[str, Any]
    selections: tuple[EvidenceSelection, ...] = field(default=())


_SORTED_STOP_TERMS = tuple(sorted(STOP_TERMS, key=len, reverse=True))


def question_terms(question: str, stop_terms: tuple[str, ...] = STOP_TERMS) -> frozenset[str]:
    text = question.lower()
    ordered_stops = _SORTED_STOP_TERMS if stop_terms is STOP_TERMS else sorted(stop_terms, key=len, reverse=True)
    for stop in ordered_stops:
        text = text.replace(stop, " ")
    terms = set(_ASCII_TERM.findall(text))
    for run in _CJK_RUN.findall(text):
        if len(run) == 1:
            terms.add(run)
        else:
            terms.update(run[index:index + 2] for index in range(len(run) - 1))
    return frozenset(terms)


def _coverage(terms: frozenset[str], text: str) -> float:
    if not terms:
        return 0.0
    lowered = text.lower()
    return sum(1 for term in terms if term in lowered) / len(terms)


def _sentences(text: str) -> list[tuple[str, int]]:
    spans = []
    for match in _SENTENCE.finditer(text):
        value = match.group().strip()
        if value:
            spans.append((value, match.start()))
    return spans


def _support_span(text: str, terms: frozenset[str]) -> tuple[tuple[int, int], float]:
    """Best-matching sentence inside one evidence text, with its character offsets."""
    if not terms:
        return (0, len(text)), 0.0
    best, best_hits = (0, len(text)), 0.0
    for sentence, offset in _sentences(text):
        hits = _coverage(terms, sentence)
        if hits > best_hits:
            best, best_hits = (offset, offset + len(sentence)), hits
    return best, best_hits


def _route_scores(candidate) -> tuple[float | None, float | None]:
    semantic = lexical = None
    for trace in candidate.traces:
        if trace.method == "vector" and trace.raw_score is not None:
            semantic = trace.raw_score if semantic is None else max(semantic, trace.raw_score)
        elif trace.method == "bm25" and trace.raw_score is not None:
            lexical = trace.raw_score if lexical is None else max(lexical, trace.raw_score)
    return semantic, lexical


def select_context(question: str, result, policy: SufficiencyPolicy = SufficiencyPolicy()) -> EvidenceDecision:
    """Decide sufficiency from the authorized evidence only; ranking stays untouched."""
    selections = []
    for candidate in result.candidates:
        record = candidate.content
        semantic, lexical = _route_scores(candidate)
        scheme = next((trace.scheme_identity for trace in candidate.traces if trace.scheme_identity), None)
        selections.append(EvidenceSelection(
            identity=record.identity, snapshot_id=candidate.traces[0].snapshot_id if candidate.traces else "",
            scheme_identity=scheme, source=dict(record.source), text=record.text, span=(0, len(record.text)),
            coverage=0.0, semantic_support=semantic, lexical_support=lexical, disclaimer=False,
        ))
    return evaluate_selections(question, tuple(selections), policy)


def evaluate_selections(question: str, selections: tuple[EvidenceSelection, ...],
                        policy: SufficiencyPolicy = SufficiencyPolicy()) -> EvidenceDecision:
    """Evaluate the supplied text afresh, including any prompt-budget span clipping."""
    terms = question_terms(question, policy.stop_terms)
    evaluated = []
    for item in selections:
        span, coverage = _support_span(item.text, terms)
        evaluated.append(replace(item, span=span, coverage=coverage,
                                 disclaimer=any(marker in item.text[span[0]:span[1]]
                                                for marker in policy.disclaimers)))
    selections = tuple(evaluated)
    supporting = [item for item in selections if item.coverage > 0]
    coverage = max((item.coverage for item in selections), default=0.0)
    semantic = max((item.semantic_support for item in selections if item.semantic_support is not None), default=None)
    lexical = max((item.lexical_support for item in selections if item.lexical_support is not None), default=None)
    observations = {
        "authorized_evidence_count": len(selections),
        "question_terms": sorted(terms),
        "question_term_count": len(terms),
        "best_question_coverage": coverage,
        "semantic_support": semantic,
        "lexical_support": lexical,
        "support_spans": [
            {"identity": item.identity.key, "span": list(item.span), "coverage": item.coverage,
             "disclaimer": item.disclaimer}
            for item in supporting
        ],
    }
    reasons: list[str] = []
    if not terms:
        # A question made only of generic interrogatives carries no subject to match, so no
        # evidence can be shown to cover it.
        reasons.append("question_has_no_content_terms")
    if len(selections) < policy.min_authorized_evidence:
        reasons.append("no_authorized_evidence")
    if terms and coverage < policy.question_coverage:
        reasons.append("question_terms_not_covered")
    if supporting and all(item.disclaimer for item in supporting):
        reasons.append("supporting_span_is_coverage_disclaimer")
    return EvidenceDecision(
        sufficient=not reasons, evaluation_version=policy.version, reasons=tuple(reasons),
        observations=observations, selections=tuple(selections),
    )


@dataclass(frozen=True)
class CitationView:
    id: str
    label: str
    kind: str
    knowledge_base_id: str
    document_id: str | None
    document_version: str | None
    document_title: str
    chunk_id: str | None
    chunk_version: str | None
    snapshot_id: str
    source: dict[str, Any]
    span: dict[str, int] | None
    links: dict[str, str]
    faq_id: str | None = None
    faq_version: str | None = None


def _current_chunk_identity(db: Connection, document_id: str, document_version: str, chunk_key: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM knowledge_document_versions v WHERE v.document_id=%s AND v.version=%s "
        "AND EXISTS (SELECT 1 FROM jsonb_array_elements(v.chunk_manifest) AS entry "
        "WHERE entry->>'identity'=%s)", (document_id, document_version, chunk_key),
    ).fetchone()
    return row is not None


def read_citation(db: Connection, actor, citation_id: str, *, row: dict | None = None) -> CitationView | None:
    """Resolve one citation for its owner after a live read check of document and chunk."""
    if row is None:
        row = db.execute("SELECT * FROM chat_citations WHERE id=%s", (citation_id,)).fetchone()
    if row is None or row["owner_id"] != actor.id:
        return None
    if row['kind'] == 'faq':
        from ..faq.access import read_predicate as faq_predicate

        faq_sql, faq_args = faq_predicate(actor)
        faq = db.execute(
            "SELECT v.question FROM faqs f JOIN faq_versions v ON v.faq_id=f.id AND v.version=f.published_version "
            f"WHERE f.id=%s AND f.published_version=%s AND {faq_sql}",
            [row['faq_id'], row['faq_version'], *faq_args],
        ).fetchone()
        if faq is None:
            return None
        return CitationView(id=row['id'],label=row['label'],kind='faq',knowledge_base_id=row['knowledge_base_id'],
            document_id=None,document_version=None,document_title=faq['question'],chunk_id=None,chunk_version=None,
            snapshot_id=row['snapshot_id'],source={'kind':'faq'},span=dict(row['span']) if row['span'] else None,
            links={'faq':f"/api/faqs/{row['faq_id']}"},faq_id=row['faq_id'],faq_version=row['faq_version'])
    predicate, args = read_predicate(actor)
    identity = EvidenceIdentity(row["knowledge_base_id"], row["document_id"], row["document_version"],
                                row["chunk_id"], row["chunk_version"])
    document = db.execute(
        "SELECT d.published_version, v.title FROM knowledge_documents d "
        "JOIN knowledge_document_versions v ON v.document_id=d.id AND v.version=d.published_version "
        f"WHERE d.id=%s AND d.published_version=%s AND {predicate} "
        "AND EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(v.chunk_manifest,'[]'::jsonb)) AS entry "
        "WHERE entry->>'identity'=%s)",
        (row["document_id"], row["document_version"], *args, identity.key),
    ).fetchone()
    if document is None:
        return None
    return CitationView(
        id=row["id"], label=row["label"], kind=row["kind"], knowledge_base_id=row["knowledge_base_id"],
        document_id=row["document_id"], document_version=row["document_version"],
        document_title=document["title"], chunk_id=row["chunk_id"], chunk_version=row["chunk_version"],
        snapshot_id=row["snapshot_id"], source=dict(row["source"]),
        span=dict(row["span"]) if row["span"] else None,
        links={"document": f"/api/documents/{row['document_id']}",
               "download": f"/api/documents/{row['document_id']}/download"},
    )


def current_evidence_mask(db: Connection, actor, used: tuple) -> list[bool]:
    """Per-entry validity under current authorization and exact version/chunk parity."""
    if not used:
        return []
    faq_indices = []
    doc_indices = []
    for idx, entry in enumerate(used):
        if isinstance(entry.identity, retrieval.FAQIdentity):
            faq_indices.append(idx)
        else:
            doc_indices.append(idx)
    valid = [False] * len(used)
    if faq_indices:
        from ..faq.access import read_predicate as faq_predicate

        faq_sql, faq_args = faq_predicate(actor)
        faq_ids = list({used[idx].identity.item_id for idx in faq_indices})
        rows = db.execute(
            f"SELECT f.id,f.published_version,f.acl_revision FROM faqs f "
            f"WHERE f.id=ANY(%s::text[]) AND {faq_sql}",
            [faq_ids, *faq_args],
        ).fetchall()
        faqs_by_id = {row["id"]: row for row in rows}
        for idx in faq_indices:
            entry = used[idx]
            row = faqs_by_id.get(entry.identity.item_id)
            if row is not None and row["published_version"] == entry.identity.version:
                if entry.acl_revision is None or row["acl_revision"] == entry.acl_revision:
                    valid[idx] = True
    if doc_indices:
        predicate, args = read_predicate(actor)
        doc_ids = list({used[idx].identity.document_id for idx in doc_indices})
        rows = db.execute(
            "SELECT d.id,d.kb_id,d.published_version,d.acl_revision,"
            "ARRAY(SELECT item->>'identity' FROM jsonb_array_elements(COALESCE(v.chunk_manifest,'[]'::jsonb)) AS item) AS chunk_keys "
            "FROM knowledge_documents d "
            "JOIN knowledge_document_versions v ON v.document_id=d.id AND v.version=d.published_version "
            f"WHERE d.id=ANY(%s::text[]) AND {predicate}",
            [doc_ids, *args],
        ).fetchall()
        docs_by_key = {
            (row["kb_id"], row["id"]): (row["published_version"], row["acl_revision"], set(row["chunk_keys"]))
            for row in rows
        }
        for idx in doc_indices:
            entry = used[idx]
            match = docs_by_key.get((entry.identity.knowledge_base_id, entry.identity.document_id))
            if match is not None and match[0] == entry.identity.document_version:
                if (entry.acl_revision is None or match[1] == entry.acl_revision) and entry.identity.key in match[2]:
                    valid[idx] = True
    return valid


def used_evidence_current(db: Connection, actor, used: tuple) -> bool:
    """Every block already sent to the model must still be authorized at its exact version."""
    return all(current_evidence_mask(db, actor, used))
