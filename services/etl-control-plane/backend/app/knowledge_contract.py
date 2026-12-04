"""Fail-Closed external KnowledgeReference contract, secret screening, and citation fingerprints.

External RAG outputs enter design, repair, and benchmark flows strictly as untrusted
auxiliary reference data. They never carry credentials or raw business rows, never
enter checkpoints as raw bodies, and never bypass deterministic EtlPlan gates.
"""
import hashlib
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

CONTRACT_VERSION = 'knowledge-contract-v1'
MAX_KNOWLEDGE_REFS = 12
MAX_CONTENT_CHARS = 2000
MAX_TITLE_CHARS = 200
MAX_REF_ID_CHARS = 128

ALLOWED_SOURCE_KINDS = (
    'glossary',
    'metadata_summary',
    'engine_rule',
    'frozen_version_example',
    'error_playbook',
)
GLOBAL_ALLOWED_SOURCE_KINDS = frozenset(('glossary', 'engine_rule', 'error_playbook'))
ALLOWED_SCOPES = ('global_readonly', 'project_scoped')
ALLOWED_KNOWLEDGE_MODES = ('none', 'external_rag')

_SECRET_PATTERNS = (
    re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'),
    re.compile(r'\bsk-[A-Za-z0-9_-]{16,}\b'),
    re.compile(r'\bgh[pousr]_[A-Za-z0-9]{20,}\b'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    re.compile(r'\bhvs\.[A-Za-z0-9_-]{16,}\b'),
    re.compile(r'(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}'),
    re.compile(r'(?i)(?:postgres(?:ql)?|mysql|redis|https?)://[^/\s:@]+:[^/\s@]+@'),
    re.compile(
        r'(?i)\b(?:password|passwd|pwd|api[_-]?key|secret[_-]?key|access[_-]?token|private[_-]?key)'
        r'\s*[:=]\s*["\']?[^\s"\',;}{]{6,}'
    ),
)


class KnowledgeRejection(Exception):
    """Fail-Closed rejection carrying only a safe reason code and Chinese detail."""

    def __init__(self, reason: str, detail: str):
        self.reason = reason
        self.detail = detail
        super().__init__(reason)


class KnowledgeReferenceInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    ref_id: str = Field(min_length=1, max_length=MAX_REF_ID_CHARS)
    source_kind: Literal['glossary', 'metadata_summary', 'engine_rule', 'frozen_version_example', 'error_playbook']
    scope: Literal['global_readonly', 'project_scoped']
    tenant_id: str | None = Field(default=None, min_length=1, max_length=36)
    project_id: str | None = Field(default=None, min_length=1, max_length=36)
    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)
    content_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


@dataclass(frozen=True)
class ValidatedKnowledge:
    prompt_items: list[dict]
    fingerprints: list[dict]


def content_digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def contains_secret_pattern(text: str) -> bool:
    return any(pattern.search(text) is not None for pattern in _SECRET_PATTERNS)


def validate_knowledge_refs(raw_refs, *, tenant_id: str, project_id: str) -> ValidatedKnowledge:
    """Validate an entire batch fail-closed and return prompt + fingerprint projections."""
    if raw_refs is None:
        return ValidatedKnowledge(prompt_items=[], fingerprints=[])
    if not isinstance(raw_refs, list):
        raise KnowledgeRejection('invalid_schema', '外部知识引用必须是数组')
    if len(raw_refs) > MAX_KNOWLEDGE_REFS:
        raise KnowledgeRejection('limit_exceeded', f'单次外部知识引用不能超过 {MAX_KNOWLEDGE_REFS} 条')

    seen_ids = set()
    prompt_items = []
    fingerprints = []
    for raw in raw_refs:
        if not isinstance(raw, dict):
            raise KnowledgeRejection('invalid_schema', '外部知识引用条目格式不合法')
        try:
            item = KnowledgeReferenceInput.model_validate(raw)
        except ValidationError:
            raise KnowledgeRejection('invalid_schema', '外部知识引用字段、类别或长度不符合契约要求') from None

        if not item.ref_id.strip() or not item.title.strip() or not item.content.strip():
            raise KnowledgeRejection('invalid_schema', '外部知识引用的标识、标题和正文不能为空白')
        if item.ref_id in seen_ids:
            raise KnowledgeRejection('duplicate_ref_id', '单次请求中存在重复的外部知识引用标识')
        seen_ids.add(item.ref_id)

        if item.scope == 'global_readonly':
            if item.tenant_id is not None or item.project_id is not None:
                raise KnowledgeRejection('scope_mismatch', '全局只读知识引用不得绑定租户或项目标识')
            if item.source_kind not in GLOBAL_ALLOWED_SOURCE_KINDS:
                raise KnowledgeRejection('scope_mismatch', '项目元数据或冻结版本示例必须声明为 project_scoped')
        else:
            if item.tenant_id != tenant_id or item.project_id != project_id:
                raise KnowledgeRejection('scope_mismatch', '项目级外部知识引用必须严格匹配当前租户与项目')

        actual_digest = content_digest(item.content)
        if item.content_sha256 is not None and item.content_sha256 != actual_digest:
            raise KnowledgeRejection('digest_mismatch', '外部知识引用内容摘要与正文不一致')

        if contains_secret_pattern(item.title) or contains_secret_pattern(item.content):
            raise KnowledgeRejection('secret_pattern_detected', '外部知识引用命中凭据特征，已整批拒收')

        prompt_items.append({
            'ref_id': item.ref_id,
            'source_kind': item.source_kind,
            'scope': item.scope,
            'title': item.title,
            'content': item.content,
        })
        fingerprints.append({
            'ref_id': item.ref_id,
            'source_kind': item.source_kind,
            'scope': item.scope,
            'content_sha256': actual_digest,
        })

    return ValidatedKnowledge(prompt_items=prompt_items, fingerprints=fingerprints)


def tag_fingerprints(fingerprints: list[dict], *, phase: str, round_number: int) -> list[dict]:
    """Attach phase and round/attempt tags to safe citation fingerprints for persistence."""
    return [
        {
            'ref_id': item['ref_id'],
            'source_kind': item['source_kind'],
            'scope': item['scope'],
            'content_sha256': item['content_sha256'],
            'phase': phase,
            'round': round_number,
        }
        for item in fingerprints
    ]


def sanitize_knowledge_citations(raw_items) -> list[dict]:
    """Bounded allowlisted projection of persisted citation fingerprints (never raw content)."""
    result = []
    for item in (raw_items or [])[-64:]:
        if not isinstance(item, dict):
            continue
        if not isinstance(item.get('ref_id'), str) or not isinstance(item.get('content_sha256'), str):
            continue
        entry = {
            'ref_id': item['ref_id'][:MAX_REF_ID_CHARS],
            'source_kind': item.get('source_kind'),
            'scope': item.get('scope'),
            'content_sha256': item['content_sha256'][:64],
        }
        if isinstance(item.get('phase'), str):
            entry['phase'] = item['phase'][:32]
        if isinstance(item.get('round'), int):
            entry['round'] = item['round']
        result.append(entry)
    return result
