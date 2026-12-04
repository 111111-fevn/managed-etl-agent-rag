"""Strict knowledge-contract-v1 validation and secret screening for managed RAG ingestion."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


def _load_shared_contract():
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "knowledge_contract_common.py"
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("knowledge_contract_common", candidate)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError(
        "Required shared contract module 'knowledge_contract_common.py' was not found in parent directories."
    )


_SHARED = _load_shared_contract()

CONTRACT_VERSION = _SHARED.CONTRACT_VERSION
MAX_REF_ID_CHARS = _SHARED.MAX_REF_ID_CHARS
MAX_TITLE_CHARS = _SHARED.MAX_TITLE_CHARS
MAX_CONTENT_CHARS = _SHARED.MAX_CONTENT_CHARS
MAX_METADATA_BYTES = _SHARED.MAX_METADATA_BYTES
MAX_UPSERT_BATCH = _SHARED.MAX_UPSERT_BATCH
MAX_QUERY_TOP_K = _SHARED.MAX_QUERY_TOP_K

SourceKind = Literal[
    "glossary",
    "metadata_summary",
    "engine_rule",
    "frozen_version_example",
    "error_playbook",
]
ScopeKind = Literal["global_readonly", "project_scoped"]

GLOBAL_ALLOWED_SOURCE_KINDS = _SHARED.GLOBAL_ALLOWED_SOURCE_KINDS
_SECRET_PATTERNS = _SHARED.SECRET_PATTERNS
_FORBIDDEN_METADATA_KEYS = _SHARED.FORBIDDEN_METADATA_KEYS


@dataclass(frozen=True)
class ScopeKey:
    """Normalized immutable scope identity uniting API None and storage '' semantics."""

    scope: ScopeKind
    tenant_id: str
    project_id: str

    @classmethod
    def from_fields(cls, scope: ScopeKind, tenant_id: str | None, project_id: str | None) -> "ScopeKey":
        if scope == "global_readonly":
            return cls(scope="global_readonly", tenant_id="", project_id="")
        return cls(scope="project_scoped", tenant_id=tenant_id or "", project_id=project_id or "")

    @property
    def api_tenant_id(self) -> str | None:
        return self.tenant_id or None if self.scope == "project_scoped" else None

    @property
    def api_project_id(self) -> str | None:
        return self.project_id or None if self.scope == "project_scoped" else None

    def chunk_pk(self, ref_id: str) -> str:
        raw = f"{self.scope}|{self.tenant_id}|{self.project_id}|{ref_id}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


class ManagedKnowledgeRejection(Exception):
    def __init__(self, code: str, detail: str, status_code: int = 422):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status_code = status_code


def content_digest(text: str) -> str:
    return _SHARED.content_digest(text)


def contains_secret_pattern(text: str) -> bool:
    return _SHARED.contains_secret_pattern(text)


def _check_metadata_safe(value: Any, depth: int = 0) -> None:
    violation = _SHARED.find_metadata_violation(value, depth)
    if violation is not None:
        raise ManagedKnowledgeRejection(violation[0], violation[1])


class ManagedKnowledgeItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref_id: str = Field(min_length=1, max_length=MAX_REF_ID_CHARS)
    source_kind: SourceKind
    scope: ScopeKind
    tenant_id: str | None = Field(default=None, min_length=1, max_length=64)
    project_id: str | None = Field(default=None, min_length=1, max_length=64)
    parent_ref_id: str | None = Field(default=None, min_length=1, max_length=MAX_REF_ID_CHARS)
    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)
    content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_contract(self) -> "ManagedKnowledgeItemInput":
        if not self.ref_id.strip() or not self.title.strip() or not self.content.strip():
            raise ValueError("ref_id, title, and content must be non-blank")
        if self.scope == "global_readonly":
            if self.tenant_id is not None or self.project_id is not None:
                raise ValueError("global_readonly items must not bind tenant_id or project_id")
            if self.source_kind not in GLOBAL_ALLOWED_SOURCE_KINDS:
                raise ValueError("metadata_summary and frozen_version_example must be project_scoped")
        else:
            if not self.tenant_id or not self.project_id:
                raise ValueError("project_scoped items require tenant_id and project_id")
        return self

    def validate_fail_closed(self) -> str:
        actual = content_digest(self.content)
        if self.content_sha256 is not None and self.content_sha256 != actual:
            raise ManagedKnowledgeRejection("digest_mismatch", "内容摘要与正文不一致")
        if (
            contains_secret_pattern(self.ref_id)
            or (self.parent_ref_id is not None and contains_secret_pattern(self.parent_ref_id))
            or contains_secret_pattern(self.title)
            or contains_secret_pattern(self.content)
        ):
            raise ManagedKnowledgeRejection("secret_pattern_detected", "知识标识、标题或正文命中高置信凭据特征，已整批拒收")
        encoded_meta = json.dumps(self.metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded_meta) > MAX_METADATA_BYTES:
            raise ManagedKnowledgeRejection("metadata_too_large", f"单条知识 metadata 体积超过上限 ({MAX_METADATA_BYTES} bytes)")
        _check_metadata_safe(self.metadata)
        return actual


class UpsertBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ManagedKnowledgeItemInput] = Field(min_length=1, max_length=MAX_UPSERT_BATCH)
    prune_parent_refs: list[str] = Field(default_factory=list, max_length=100)


class PruneParentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: ScopeKind
    tenant_id: str | None = Field(default=None, min_length=1, max_length=64)
    project_id: str | None = Field(default=None, min_length=1, max_length=64)
    parent_ref_id: str = Field(min_length=1, max_length=MAX_REF_ID_CHARS)
    active_ref_ids: list[str] = Field(default_factory=list, max_length=5000)

    @model_validator(mode="after")
    def validate_scope(self) -> "PruneParentRequest":
        if not self.parent_ref_id.strip():
            raise ValueError("parent_ref_id must be non-blank")
        if self.scope == "global_readonly":
            if self.tenant_id is not None or self.project_id is not None:
                raise ValueError("global_readonly prune must not bind tenant_id or project_id")
        else:
            if not self.tenant_id or not self.project_id:
                raise ValueError("project_scoped prune requires tenant_id and project_id")
        return self


class QueryManagedKnowledgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=64)
    project_id: str = Field(min_length=1, max_length=64)
    query: str = Field(min_length=1, max_length=4000)
    top_k: int = Field(default=8, ge=1, le=MAX_QUERY_TOP_K)
    source_kinds: list[SourceKind] | None = None
    include_global: bool = True
    include_metadata: bool = False
    include_scope_total: bool = False
    exact_terms: list[str] = Field(default_factory=list, max_length=64)
    error_codes: list[str] = Field(default_factory=list, max_length=32)
    source_kind_boosts: dict[SourceKind, float] = Field(default_factory=dict)
    use_mmr: bool = True
    mmr_lambda: float = Field(default=0.75, ge=0.0, le=1.0)
