"""Shared knowledge-contract-v1 constants, secret patterns, and metadata guards.

Single source of truth shared by fusion-orchestrator, rag-knowledge, and evals
while keeping services/etl-control-plane strictly zero-intrusion.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

CONTRACT_VERSION = "knowledge-contract-v1"
MAX_KNOWLEDGE_REFS = 12
MAX_REF_ID_CHARS = 128
MAX_TITLE_CHARS = 200
MAX_CONTENT_CHARS = 2000
MAX_METADATA_BYTES = 8192
MAX_UPSERT_BATCH = 200
MAX_QUERY_TOP_K = 24

ALLOWED_SOURCE_KINDS = frozenset(
    ("glossary", "metadata_summary", "engine_rule", "frozen_version_example", "error_playbook")
)
GLOBAL_ALLOWED_SOURCE_KINDS = frozenset(("glossary", "engine_rule", "error_playbook"))

SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{20,}(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9_])AKIA[0-9A-Z]{16}(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9_])hvs\.[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_])"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"(?i)(?:postgres(?:ql)?|mysql|redis|https?)://[^/\s:@]+:[^/\s@]+@"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9_])(?:password|passwd|pwd|api[_-]?key|secret[_-]?key|access[_-]?token|private[_-]?key)"
        r"\s*[:=]\s*[\"']?[^\s\"',;}{]{6,}"
    ),
)

FORBIDDEN_METADATA_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "secret_value",
        "raw_secret",
        "api_key",
        "private_key",
        "access_token",
        "refresh_token",
        "dsn",
        "connection_string",
        "samples",
        "sample_rows",
        "raw_rows",
        "rows",
        "secret_reference_id",
        "secret_version",
    }
)


def content_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def contains_secret_pattern(text: str) -> bool:
    return any(pattern.search(text) is not None for pattern in SECRET_PATTERNS)


def find_metadata_violation(value: Any, depth: int = 0) -> tuple[str, str] | None:
    """Return (code, detail) if value contains a secret, forbidden key, or exceeds max depth."""
    if depth > 8:
        return ("metadata_too_deep", "metadata 嵌套层级超过上限")
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                if key.lower() in FORBIDDEN_METADATA_KEYS:
                    return ("forbidden_metadata_field", f"禁止在知识元数据中写入敏感或原始样本字段：{key}")
                if contains_secret_pattern(key):
                    return ("secret_pattern_detected", "知识元数据键名命中高置信凭据特征，已整批拒收")
            nested = find_metadata_violation(item, depth + 1)
            if nested is not None:
                return nested
    elif isinstance(value, (list, tuple)):
        for item in value:
            nested = find_metadata_violation(item, depth + 1)
            if nested is not None:
                return nested
    elif isinstance(value, str):
        if contains_secret_pattern(value):
            return ("secret_pattern_detected", "知识元数据命中高置信凭据特征，已整批拒收")
    return None
