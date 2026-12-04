"""Domain-aware semantic decomposition of ETL KnowledgeExport items and glossary loader."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .contract import (
    ALLOWED_SOURCE_KINDS,
    GLOBAL_ALLOWED_SOURCE_KINDS,
    MAX_CONTENT_CHARS,
    MAX_REF_ID_CHARS,
    MAX_TITLE_CHARS,
    contains_secret_in_value,
    contains_secret_pattern,
    content_digest,
)


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _bounded_ref_id(prefix: str, suffix: str) -> str:
    candidate = f"{prefix}{suffix}"
    if len(candidate) <= MAX_REF_ID_CHARS:
        return candidate
    short_hash = content_digest(candidate)[:10]
    head = candidate[: MAX_REF_ID_CHARS - 11]
    return f"{head}:{short_hash}"


def split_export_item(item: dict[str, Any], *, max_chars: int = 1800) -> tuple[list[dict[str, Any]], list[str]]:
    """Split a KnowledgeExport item into compact, high-recall chunks <= max_chars.

    Returns (upsert_items, parent_refs_to_prune).
    """
    export_kind = item.get("export_kind")
    parent_ref = str(item["ref_id"])

    if export_kind == "metadata_profiles":
        return _split_metadata_profile(item, parent_ref=parent_ref, max_chars=max_chars)
    if export_kind == "gate_rules":
        return _split_gate_rule(item, parent_ref=parent_ref, max_chars=max_chars)
    if export_kind == "frozen_versions":
        return _split_frozen_version(item, parent_ref=parent_ref, max_chars=max_chars)

    content = str(item.get("content") or "")
    if len(content) <= max_chars:
        return [
            _make_upsert(
                item,
                ref_id=parent_ref,
                parent_ref_id=parent_ref,
                title=item["title"],
                content=content,
                max_chars=max_chars,
            )
        ], [parent_ref]
    return _chunk_text_item(item, parent_ref=parent_ref, text=content, max_chars=max_chars), [parent_ref]


def _make_upsert(
    base: dict[str, Any],
    *,
    ref_id: str,
    parent_ref_id: str,
    title: str,
    content: str,
    max_chars: int = MAX_CONTENT_CHARS,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    meta = dict(base.get("metadata") or {})
    if extra_meta:
        meta.update(extra_meta)
    # Scan raw untruncated text, IDs, and recursive metadata BEFORE truncation so boundary secrets cannot bypass.
    has_secret = (
        contains_secret_pattern(ref_id)
        or contains_secret_pattern(parent_ref_id)
        or contains_secret_pattern(title)
        or contains_secret_pattern(content)
        or contains_secret_in_value(meta)
    )
    hard_limit = max(1, min(int(max_chars), MAX_CONTENT_CHARS))
    bounded_content = content[:hard_limit] if len(content) > hard_limit else content
    scope = base["scope"]
    chunk: dict[str, Any] = {
        "ref_id": ref_id[:MAX_REF_ID_CHARS],
        "parent_ref_id": parent_ref_id[:MAX_REF_ID_CHARS],
        "source_kind": base["source_kind"],
        "scope": scope,
        "tenant_id": base.get("tenant_id") if scope == "project_scoped" else None,
        "project_id": base.get("project_id") if scope == "project_scoped" else None,
        "title": title[:MAX_TITLE_CHARS],
        "content": bounded_content,
        "content_sha256": content_digest(bounded_content),
        "metadata": meta,
    }
    if has_secret:
        chunk["_secret_detected"] = True
    return chunk


def _split_metadata_profile(
    item: dict[str, Any],
    *,
    parent_ref: str,
    max_chars: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    payload = item.get("payload") or {}
    meta_conn_id = (item.get("metadata") or {}).get("connection_id")
    connection_id = payload.get("connection_id") or meta_conn_id
    stable_parent_ref = f"connection:{connection_id}" if connection_id else parent_ref

    tables = payload.get("tables") or []
    if not tables:
        content = str(item.get("content") or "")
        return [
            _make_upsert(
                item,
                ref_id=parent_ref,
                parent_ref_id=stable_parent_ref,
                title=item["title"],
                content=content,
                max_chars=max_chars,
            )
        ], [stable_parent_ref]

    header_common = {
        "connection_id": connection_id,
        "profile_id": payload.get("profile_id"),
        "connection_name": payload.get("name"),
        "kind": payload.get("kind"),
        "direction": payload.get("direction"),
        "resource_id": payload.get("resource_id"),
    }
    chunks: list[dict[str, Any]] = []
    for table in tables:
        tname = str(table.get("name") or "unknown")
        cols = list(table.get("columns") or [])
        stats = {k: table[k] for k in ("approx_rows", "approx_bytes", "statistics_kind") if k in table}
        col_lines = [
            f"- {c.get('name')}: {c.get('type')} "
            f"({'NULL' if c.get('nullable', True) else 'NOT NULL'}"
            f"{', ' + str(c['key']) if c.get('key') else ''})"
            for c in cols
        ]
        prefix = (
            f"MetadataProfile {header_common['kind']}:{header_common['connection_name']} "
            f"({header_common['direction']}), profile_id={header_common['profile_id']}, "
            f"connection_id={header_common['connection_id']}, resource_id={header_common['resource_id']}\n"
            f"Table: {tname}"
            + (f" | stats={_compact_json(stats)}" if stats else "")
            + "\nColumns:\n"
        )
        full_text = prefix + "\n".join(col_lines)
        if len(full_text) <= max_chars:
            chunks.append(
                _make_upsert(
                    item,
                    ref_id=_bounded_ref_id(parent_ref, f"#table:{tname}"),
                    parent_ref_id=stable_parent_ref,
                    title=f"{item['title']} / 表 {tname}",
                    content=full_text,
                    max_chars=max_chars,
                    extra_meta={"table": tname, "column_count": len(cols)},
                )
            )
        else:
            part_lines: list[str] = []
            part_num = 1
            for line in col_lines:
                candidate = prefix + "\n".join([*part_lines, line])
                if len(candidate) > max_chars and part_lines:
                    chunks.append(
                        _make_upsert(
                            item,
                            ref_id=_bounded_ref_id(parent_ref, f"#table:{tname}:p{part_num}"),
                            parent_ref_id=stable_parent_ref,
                            title=f"{item['title']} / 表 {tname} (part {part_num})",
                            content=prefix + "\n".join(part_lines),
                            max_chars=max_chars,
                            extra_meta={"table": tname, "part": part_num},
                        )
                    )
                    part_num += 1
                    part_lines = [line]
                else:
                    part_lines.append(line)
            if part_lines:
                chunks.append(
                    _make_upsert(
                        item,
                        ref_id=_bounded_ref_id(parent_ref, f"#table:{tname}:p{part_num}"),
                        parent_ref_id=stable_parent_ref,
                        title=f"{item['title']} / 表 {tname} (part {part_num})",
                        content=prefix + "\n".join(part_lines),
                        max_chars=max_chars,
                        extra_meta={"table": tname, "part": part_num},
                    )
                )
    return chunks, [stable_parent_ref]


def _split_gate_rule(
    item: dict[str, Any],
    *,
    parent_ref: str,
    max_chars: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    payload = item.get("payload") or {}
    error_codes = payload.get("error_codes")
    if isinstance(error_codes, dict) and error_codes:
        chunks: list[dict[str, Any]] = []
        for code, explanation in sorted(error_codes.items()):
            text = (
                f"确定性门禁错误码排障 [{code}]\n"
                f"原因与修复指引：{explanation}\n"
                f"规则来源：{item['title']}"
            )
            chunks.append(
                _make_upsert(
                    item,
                    ref_id=_bounded_ref_id("playbook:gate-errors#", str(code)),
                    parent_ref_id=parent_ref,
                    title=f"门禁错误码排障：{code}",
                    content=text,
                    max_chars=max_chars,
                    extra_meta={"error_code": str(code)},
                )
            )
        return chunks, [parent_ref]

    # Compact readable formatting for engine_rule / repair limits
    lines = [f"{item['title']}"]
    for key, val in payload.items():
        if key == "rules" and isinstance(val, list):
            lines.append("规则明细：")
            for rule in val:
                lines.append(f"- {rule}")
        else:
            lines.append(f"{key}: {_compact_json(val)}")
    text = "\n".join(lines)
    if len(text) <= max_chars:
        return [
            _make_upsert(
                item,
                ref_id=parent_ref,
                parent_ref_id=parent_ref,
                title=item["title"],
                content=text,
                max_chars=max_chars,
            )
        ], [parent_ref]
    return _chunk_text_item(item, parent_ref=parent_ref, text=text, max_chars=max_chars), [parent_ref]


def _split_frozen_version(
    item: dict[str, Any],
    *,
    parent_ref: str,
    max_chars: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    payload = item.get("payload") or {}
    plan = payload.get("normalized_plan") or {}
    summary_obj = {
        "version_id": payload.get("version_id"),
        "name": payload.get("name"),
        "source": plan.get("source"),
        "target": plan.get("target"),
        "tools": plan.get("tools"),
        "budget": plan.get("budget"),
        "quality": plan.get("quality"),
        "cleaning": plan.get("cleaning"),
        "filters": plan.get("filters"),
        "allow_empty": plan.get("allow_empty"),
        "incremental": plan.get("incremental"),
        "current_dimension": plan.get("current_dimension"),
    }
    mappings = list(plan.get("mappings") or [])
    full_obj = {**summary_obj, "mappings": mappings}
    full_text = f"Frozen PipelineVersion {payload.get('name')}:\n" + _compact_json(full_obj)
    if len(full_text) <= max_chars:
        return [
            _make_upsert(
                item,
                ref_id=parent_ref,
                parent_ref_id=parent_ref,
                title=item["title"],
                content=full_text,
                max_chars=max_chars,
            )
        ], [parent_ref]

    chunks: list[dict[str, Any]] = []
    summary_text = f"Frozen PipelineVersion {payload.get('name')} (summary):\n" + _compact_json(summary_obj)
    if len(summary_text) <= max_chars:
        chunks.append(
            _make_upsert(
                item,
                ref_id=_bounded_ref_id(parent_ref, "#summary"),
                parent_ref_id=parent_ref,
                title=f"{item['title']} (summary)",
                content=summary_text,
                max_chars=max_chars,
                extra_meta={"part": "summary"},
            )
        )
    else:
        chunks.extend(
            _chunk_text_item(
                {**item, "title": f"{item['title']} (summary)"},
                parent_ref=parent_ref,
                text=summary_text,
                max_chars=max_chars,
                ref_prefix=f"{parent_ref}#summary",
            )
        )
    batch: list[dict[str, Any]] = []
    part = 1
    for mapping in mappings:
        candidate_text = (
            f"Frozen PipelineVersion {payload.get('name')} mappings (part {part}):\n"
            + _compact_json([*batch, mapping])
        )
        if len(candidate_text) > max_chars and batch:
            chunks.append(
                _make_upsert(
                    item,
                    ref_id=_bounded_ref_id(parent_ref, f"#mappings:{part}"),
                    parent_ref_id=parent_ref,
                    title=f"{item['title']} (mappings part {part})",
                    content=(
                        f"Frozen PipelineVersion {payload.get('name')} mappings (part {part}):\n"
                        + _compact_json(batch)
                    ),
                    max_chars=max_chars,
                    extra_meta={"part": f"mappings:{part}"},
                )
            )
            part += 1
            batch = [mapping]
        else:
            batch.append(mapping)
    if batch:
        chunks.append(
            _make_upsert(
                item,
                ref_id=_bounded_ref_id(parent_ref, f"#mappings:{part}"),
                parent_ref_id=parent_ref,
                title=f"{item['title']} (mappings part {part})",
                content=(
                    f"Frozen PipelineVersion {payload.get('name')} mappings (part {part}):\n"
                    + _compact_json(batch)
                ),
                max_chars=max_chars,
                extra_meta={"part": f"mappings:{part}"},
            )
        )
    return chunks, [parent_ref]


def _chunk_text_item(
    item: dict[str, Any],
    *,
    parent_ref: str,
    text: str,
    max_chars: int,
    ref_prefix: str | None = None,
) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    effective_max = max(1, min(int(max_chars), MAX_CONTENT_CHARS))
    step = max(effective_max - 120, 200)
    idx = 0
    part = 1
    prefix = ref_prefix or parent_ref
    while idx < len(text):
        piece = text[idx : idx + effective_max]
        chunks.append(
            _make_upsert(
                item,
                ref_id=_bounded_ref_id(prefix, f"#p{part}"),
                parent_ref_id=parent_ref,
                title=f"{item['title']} (part {part})",
                content=piece,
                max_chars=effective_max,
                extra_meta={"part": part},
            )
        )
        if idx + effective_max >= len(text):
            break
        idx += step
        part += 1
    return chunks


def load_glossary_bundle(
    glossary_dir: str | Path,
    *,
    tenant_id: str,
    project_id: str,
    max_chars: int = 1800,
) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    """Load glossary JSON files, returning (items, parsed_parent_refs, failed_parent_refs).

    Distinguishes validly parsed empty files (eligible for deletion reconciliation) from
    corrupted/unreadable files (never pruned so transient parse errors cannot wipe data).
    """
    root = Path(glossary_dir)
    if not root.exists() or not root.is_dir():
        return [], set(), set()
    results: list[dict[str, Any]] = []
    parsed_parents: set[str] = set()
    failed_parents: set[str] = set()
    for path in sorted(root.glob("*.json")):
        parent_ref = f"glossary_file:{path.name}"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            failed_parents.add(parent_ref)
            continue
        if isinstance(raw, dict):
            entries = raw.get("items", [])
        elif isinstance(raw, list):
            entries = raw
        else:
            failed_parents.add(parent_ref)
            continue
        if not isinstance(entries, list):
            failed_parents.add(parent_ref)
            continue
        parsed_parents.add(parent_ref)
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            scope = entry.get("scope", "global_readonly")
            source_kind = entry.get("source_kind", "glossary")
            if scope == "global_readonly":
                if source_kind not in GLOBAL_ALLOWED_SOURCE_KINDS:
                    continue
                item_tenant, item_project = None, None
            elif scope == "project_scoped":
                if source_kind not in ALLOWED_SOURCE_KINDS:
                    continue
                if entry.get("tenant_id") != tenant_id or entry.get("project_id") != project_id:
                    continue
                item_tenant, item_project = tenant_id, project_id
            else:
                continue
            raw_ref_id = str(entry.get("ref_id") or "").strip()
            raw_title = str(entry.get("title") or "").strip()
            raw_content = str(entry.get("content") or "").strip()
            if not raw_ref_id or not raw_title or not raw_content:
                continue
            base = {
                "source_kind": source_kind,
                "scope": scope,
                "tenant_id": item_tenant,
                "project_id": item_project,
                "metadata": {"glossary_file": path.name},
            }
            chunk = _make_upsert(
                base,
                ref_id=raw_ref_id,
                parent_ref_id=parent_ref,
                title=raw_title,
                content=raw_content,
                max_chars=max_chars,
            )
            if chunk.pop("_secret_detected", False):
                continue
            results.append(chunk)
    return results, parsed_parents, failed_parents


def load_glossary_items(
    glossary_dir: str | Path,
    *,
    tenant_id: str,
    project_id: str,
    max_chars: int = 1800,
) -> list[dict[str, Any]]:
    """Load configurable JSON glossary files applicable to global_readonly or (tenant_id, project_id)."""
    items, _, _ = load_glossary_bundle(
        glossary_dir,
        tenant_id=tenant_id,
        project_id=project_id,
        max_chars=max_chars,
    )
    return items
