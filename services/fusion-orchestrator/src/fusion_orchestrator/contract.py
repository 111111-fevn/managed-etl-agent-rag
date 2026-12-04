"""Fail-Closed knowledge-contract-v1 assembly, trimming, digesting, and secret screening."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any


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
MAX_KNOWLEDGE_REFS = _SHARED.MAX_KNOWLEDGE_REFS
MAX_CONTENT_CHARS = _SHARED.MAX_CONTENT_CHARS
MAX_TITLE_CHARS = _SHARED.MAX_TITLE_CHARS
MAX_REF_ID_CHARS = _SHARED.MAX_REF_ID_CHARS
ALLOWED_SOURCE_KINDS = _SHARED.ALLOWED_SOURCE_KINDS
GLOBAL_ALLOWED_SOURCE_KINDS = _SHARED.GLOBAL_ALLOWED_SOURCE_KINDS
_SECRET_PATTERNS = _SHARED.SECRET_PATTERNS
_FORBIDDEN_METADATA_KEYS = _SHARED.FORBIDDEN_METADATA_KEYS


def content_digest(text: str) -> str:
    return _SHARED.content_digest(text)


def contains_secret_pattern(text: str) -> bool:
    return _SHARED.contains_secret_pattern(text)


def contains_secret_in_value(value: Any, depth: int = 0) -> bool:
    """Recursively scan strings, lists, and dicts (both keys and values) for secret patterns or forbidden keys."""
    return _SHARED.find_metadata_violation(value, depth) is not None


def assemble_knowledge_refs(
    raw_hits: list[dict[str, Any]],
    *,
    tenant_id: str,
    project_id: str,
    max_refs: int = MAX_KNOWLEDGE_REFS,
    max_content_chars: int = MAX_CONTENT_CHARS,
    category_balance: bool = False,
    floor_categories: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, str]]]:
    """Build strictly valid knowledge-contract-v1 KnowledgeReference list + trace citations.

    Screens every candidate for scope, source_kind, duplicate ref_id, and secret patterns
    before optionally balancing category coverage across `limit_refs`.
    """
    limit_refs = min(max_refs, MAX_KNOWLEDGE_REFS)
    limit_chars = min(max_content_chars, MAX_CONTENT_CHARS)

    seen_ref_ids: set[str] = set()
    valid_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    dropped: list[dict[str, str]] = []

    for hit in raw_hits:
        if not category_balance and len(valid_pairs) >= limit_refs:
            dropped.append({"ref_id": str(hit.get("ref_id", "")), "reason": "limit_exceeded"})
            continue

        raw_ref_id = str(hit.get("ref_id") or "").strip()
        raw_parent_ref_id = str(hit.get("parent_ref_id") or "").strip()
        source_kind = str(hit.get("source_kind") or "").strip()
        scope = str(hit.get("scope") or "").strip()
        raw_title = str(hit.get("title") or "").strip()
        raw_content = str(hit.get("content") or "").strip()
        raw_metadata = hit.get("metadata")

        ref_id = raw_ref_id[:MAX_REF_ID_CHARS]
        title = raw_title[:MAX_TITLE_CHARS]

        if not ref_id or not title or not raw_content:
            dropped.append({"ref_id": ref_id, "reason": "empty_required_field"})
            continue
        # Scan raw untruncated fields + IDs + metadata BEFORE any truncation so boundary secrets cannot slip through.
        if (
            contains_secret_pattern(raw_ref_id)
            or (raw_parent_ref_id and contains_secret_pattern(raw_parent_ref_id))
            or contains_secret_pattern(raw_title)
            or contains_secret_pattern(raw_content)
            or (raw_metadata is not None and contains_secret_in_value(raw_metadata))
        ):
            dropped.append({"ref_id": ref_id, "reason": "secret_pattern_detected"})
            continue
        if source_kind not in ALLOWED_SOURCE_KINDS:
            dropped.append({"ref_id": ref_id, "reason": "invalid_source_kind"})
            continue
        if ref_id in seen_ref_ids:
            dropped.append({"ref_id": ref_id, "reason": "duplicate_ref_id"})
            continue

        if scope == "global_readonly":
            if hit.get("tenant_id") is not None or hit.get("project_id") is not None:
                dropped.append({"ref_id": ref_id, "reason": "global_scope_bound_tenant"})
                continue
            if source_kind not in GLOBAL_ALLOWED_SOURCE_KINDS:
                dropped.append({"ref_id": ref_id, "reason": "global_disallowed_source_kind"})
                continue
            item_tenant = None
            item_project = None
        elif scope == "project_scoped":
            if hit.get("tenant_id") != tenant_id or hit.get("project_id") != project_id:
                dropped.append({"ref_id": ref_id, "reason": "cross_tenant_or_project_mismatch"})
                continue
            item_tenant = tenant_id
            item_project = project_id
        else:
            dropped.append({"ref_id": ref_id, "reason": "invalid_scope"})
            continue

        content = raw_content
        if len(content) > limit_chars:
            content = content[: max(limit_chars - 3, 1)].rstrip() + "..."

        digest = content_digest(content)
        seen_ref_ids.add(ref_id)
        ref_obj = {
            "ref_id": ref_id,
            "source_kind": source_kind,
            "scope": scope,
            "tenant_id": item_tenant,
            "project_id": item_project,
            "title": title,
            "content": content,
            "content_sha256": digest,
        }
        cite_obj = {
            "ref_id": ref_id,
            "source_kind": source_kind,
            "scope": scope,
            "score": hit.get("score"),
            "matched_terms": list(hit.get("matched_terms") or []),
            "routes": list(hit.get("routes") or []),
        }
        valid_pairs.append((ref_obj, cite_obj))

    if len(valid_pairs) <= limit_refs:
        selected = valid_pairs
        overflow: list[tuple[dict[str, Any], dict[str, Any]]] = []
    else:
        selected = list(valid_pairs[:limit_refs])
        overflow = list(valid_pairs[limit_refs:])
        if category_balance and limit_refs >= 3 and floor_categories:
            counts: dict[str, int] = {}
            for ref_obj, _ in selected:
                sk = ref_obj["source_kind"]
                counts[sk] = counts.get(sk, 0) + 1

            for target_cat in floor_categories:
                if counts.get(target_cat, 0) > 0:
                    continue
                promote_idx = next(
                    (i for i, (ref_obj, _) in enumerate(overflow) if ref_obj["source_kind"] == target_cat),
                    None,
                )
                if promote_idx is None:
                    continue
                # Replace the lowest-ranked item in `selected` (never rank 0) whose category appears >= 2 times.
                replace_idx = next(
                    (
                        idx
                        for idx in range(len(selected) - 1, 0, -1)
                        if counts.get(selected[idx][0]["source_kind"], 0) >= 2
                    ),
                    None,
                )
                if replace_idx is None:
                    continue
                demoted = selected[replace_idx]
                promoted = overflow.pop(promote_idx)
                selected[replace_idx] = promoted
                overflow.insert(0, demoted)
                old_cat = demoted[0]["source_kind"]
                counts[old_cat] = counts.get(old_cat, 1) - 1
                counts[target_cat] = counts.get(target_cat, 0) + 1

        for ref_obj, _ in overflow:
            dropped.append({"ref_id": ref_obj["ref_id"], "reason": "limit_exceeded"})

    knowledge_refs = [pair[0] for pair in selected]
    citations = [pair[1] for pair in selected]
    return knowledge_refs, citations, dropped
