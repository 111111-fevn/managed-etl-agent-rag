"""Hard-isolated multi-tenant storage backends (PostgreSQL + In-Memory verification mode)."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from threading import RLock
from time import perf_counter
from typing import Any

from psycopg.types.json import Jsonb

from ..config import Settings
from ..db import connect
from .contract import (
    GLOBAL_ALLOWED_SOURCE_KINDS,
    ManagedKnowledgeItemInput,
    ManagedKnowledgeRejection,
    QueryManagedKnowledgeRequest,
    ScopeKey,
)
from .retrieval import (
    EmbeddingClient,
    RankInput,
    StoredChunk,
    build_embedding_query_text,
    close_rerank_clients,
    hybrid_rank_chunks,
)

logger = logging.getLogger(__name__)

_MANUAL_GLOSSARY_ORIGIN = "fusion_glossary_api"
_MANUAL_GLOSSARY_PARENT_REF = "manual_glossary"
_SYNC_MANAGED_SOURCE_KINDS = frozenset(("metadata_summary", "frozen_version_example"))
_MAX_FALLBACK_SCAN_ROWS = 500
_AUTO_BACKFILL_LIMIT = 8


def _expected_embedding_model(embedder: EmbeddingClient) -> str:
    return embedder.model_name if embedder.configured else "lexical_hash_fallback"


def _vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


def _parse_pgvector_text(raw: Any) -> tuple[float, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        return tuple(float(v) for v in raw) if raw else None
    if isinstance(raw, str):
        text = raw.strip()
        if len(text) >= 2 and text[0] == "[" and text[-1] == "]":
            inner = text[1:-1].strip()
            if not inner:
                return None
            try:
                return tuple(float(part) for part in inner.split(","))
            except ValueError:
                return None
    return None


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_manual_overwrite_conflict(
    item: ManagedKnowledgeItemInput,
    *,
    existing_parent_ref_id: str | None,
    existing_source_kind: str | None,
) -> bool:
    if item.metadata.get("origin") != _MANUAL_GLOSSARY_ORIGIN:
        return False
    if existing_source_kind in _SYNC_MANAGED_SOURCE_KINDS:
        return True
    if existing_parent_ref_id is not None and existing_parent_ref_id != _MANUAL_GLOSSARY_PARENT_REF:
        return True
    return False


def _deduplicate_and_sort_items(
    items: list[ManagedKnowledgeItemInput],
    digests: list[str],
) -> list[tuple[ManagedKnowledgeItemInput, str, ScopeKey, str]]:
    """Deduplicate duplicate PKs within a batch (last-write-wins) and sort deterministically to avoid lock deadlocks."""
    by_pk: dict[str, tuple[ManagedKnowledgeItemInput, str, ScopeKey, str]] = {}
    for item, digest in zip(items, digests):
        skey = ScopeKey.from_fields(item.scope, item.tenant_id, item.project_id)
        pk = skey.chunk_pk(item.ref_id)
        by_pk[pk] = (item, digest, skey, pk)
    return sorted(
        by_pk.values(),
        key=lambda entry: (entry[2].scope, entry[2].tenant_id, entry[2].project_id, entry[0].ref_id),
    )


class InMemoryManagedKnowledgeStore:
    """Thread-safe in-memory store with identical tenant/project hard isolation semantics."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.embedder = EmbeddingClient(settings)
        self._lock = RLock()
        self._chunks: dict[str, StoredChunk] = {}

    def close(self) -> None:
        self.embedder.close()

    def upsert_batch(
        self,
        items: list[ManagedKnowledgeItemInput],
        *,
        prune_parent_refs: list[str] = (),
    ) -> dict[str, Any]:
        digests = [item.validate_fail_closed() for item in items]
        deduped = _deduplicate_and_sort_items(items, digests)
        inserted = 0
        updated = 0
        skipped = 0
        pruned = 0
        now_iso = datetime.now(timezone.utc).isoformat()

        to_embed_indices: list[int] = []
        to_embed_texts: list[str] = []
        expected_model = _expected_embedding_model(self.embedder)

        with self._lock:
            for idx, (item, digest, _skey, pk) in enumerate(deduped):
                existing = self._chunks.get(pk)
                if existing is not None and _is_manual_overwrite_conflict(
                    item,
                    existing_parent_ref_id=existing.parent_ref_id,
                    existing_source_kind=existing.source_kind,
                ):
                    raise ManagedKnowledgeRejection(
                        "managed_source_conflict",
                        f"禁止手工词典覆盖同步托管条目：{item.ref_id}",
                        status_code=409,
                    )
                if (
                    existing is not None
                    and existing.content_sha256 == digest
                    and existing.title == item.title
                    and existing.source_kind == item.source_kind
                    and existing.metadata == item.metadata
                    and existing.parent_ref_id == item.parent_ref_id
                    and existing.embedding is not None
                    and existing.embedding_model == expected_model
                ):
                    skipped += 1
                    continue
                to_embed_indices.append(idx)
                to_embed_texts.append(f"{item.title}\n{item.content}")

        vectors, emb_mode = self.embedder.embed(to_embed_texts) if to_embed_texts else ([], "none")
        vec_by_idx = {idx: tuple(vec) for idx, vec in zip(to_embed_indices, vectors)}

        with self._lock:
            # Re-verify ownership under write lock so concurrent writes cannot bypass conflict guard.
            for idx, (item, _digest, _skey, pk) in enumerate(deduped):
                if idx not in vec_by_idx:
                    continue
                existing = self._chunks.get(pk)
                if existing is not None and _is_manual_overwrite_conflict(
                    item,
                    existing_parent_ref_id=existing.parent_ref_id,
                    existing_source_kind=existing.source_kind,
                ):
                    raise ManagedKnowledgeRejection(
                        "managed_source_conflict",
                        f"禁止手工词典覆盖同步托管条目：{item.ref_id}",
                        status_code=409,
                    )

            incoming_by_parent: dict[tuple[ScopeKey, str], set[str]] = {}
            for idx, (item, digest, skey, pk) in enumerate(deduped):
                if item.parent_ref_id:
                    incoming_by_parent.setdefault((skey, item.parent_ref_id), set()).add(item.ref_id)
                if idx not in vec_by_idx:
                    continue
                existed = pk in self._chunks
                self._chunks[pk] = StoredChunk(
                    id=pk,
                    scope=skey.scope,
                    tenant_id=skey.api_tenant_id,
                    project_id=skey.api_project_id,
                    source_kind=item.source_kind,
                    ref_id=item.ref_id,
                    parent_ref_id=item.parent_ref_id,
                    title=item.title,
                    content=item.content,
                    content_sha256=digest,
                    metadata=dict(item.metadata),
                    embedding=vec_by_idx[idx],
                    embedding_model=self.embedder.model_name if emb_mode == "openai_compatible" else emb_mode,
                    updated_at=now_iso,
                )
                if existed:
                    updated += 1
                else:
                    inserted += 1

            prune_set = set(prune_parent_refs)
            if prune_set:
                for (skey, parent_ref), active_refs in incoming_by_parent.items():
                    if parent_ref not in prune_set:
                        continue
                    stale_pks = [
                        cid
                        for cid, ch in self._chunks.items()
                        if ch.scope == skey.scope
                        and (ch.tenant_id or "") == skey.tenant_id
                        and (ch.project_id or "") == skey.project_id
                        and ch.parent_ref_id == parent_ref
                        and ch.ref_id not in active_refs
                    ]
                    for stale_pk in stale_pks:
                        del self._chunks[stale_pk]
                        pruned += 1

        return {
            "total": len(deduped),
            "inserted": inserted,
            "updated": updated,
            "skipped": skipped,
            "pruned": pruned,
            "embedding_mode": emb_mode,
        }

    def prune_parent(
        self,
        *,
        scope_key: ScopeKey,
        parent_ref_id: str,
        active_ref_ids: list[str],
    ) -> int:
        active = set(active_ref_ids)
        with self._lock:
            stale_pks = [
                cid
                for cid, ch in self._chunks.items()
                if ch.scope == scope_key.scope
                and (ch.tenant_id or "") == scope_key.tenant_id
                and (ch.project_id or "") == scope_key.project_id
                and ch.parent_ref_id == parent_ref_id
                and ch.ref_id not in active
            ]
            for stale_pk in stale_pks:
                del self._chunks[stale_pk]
            return len(stale_pks)

    def backfill_degraded_embeddings(self, *, limit: int = 32) -> int:
        if not self.embedder.configured or limit <= 0:
            return 0
        with self._lock:
            targets = [
                ch
                for ch in self._chunks.values()
                if (ch.embedding_model or "").startswith("lexical_hash_fallback")
            ][:limit]
        if not targets:
            return 0
        vectors, emb_mode = self.embedder.embed([f"{ch.title}\n{ch.content}" for ch in targets])
        if emb_mode != "openai_compatible":
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        updated = 0
        with self._lock:
            for ch, vec in zip(targets, vectors):
                current = self._chunks.get(ch.id)
                if current is None or current.content_sha256 != ch.content_sha256:
                    continue
                self._chunks[ch.id] = StoredChunk(
                    id=current.id,
                    scope=current.scope,
                    tenant_id=current.tenant_id,
                    project_id=current.project_id,
                    source_kind=current.source_kind,
                    ref_id=current.ref_id,
                    parent_ref_id=current.parent_ref_id,
                    title=current.title,
                    content=current.content,
                    content_sha256=current.content_sha256,
                    metadata=current.metadata,
                    embedding=tuple(vec),
                    embedding_model=self.embedder.model_name,
                    updated_at=now_iso,
                )
                updated += 1
        return updated

    def query(self, req: QueryManagedKnowledgeRequest) -> dict[str, Any]:
        started = perf_counter()
        allowed_kinds = set(req.source_kinds) if req.source_kinds else None
        with self._lock:
            scoped: list[StoredChunk] = []
            for ch in self._chunks.values():
                if allowed_kinds is not None and ch.source_kind not in allowed_kinds:
                    continue
                if ch.scope == "project_scoped":
                    if ch.tenant_id == req.tenant_id and ch.project_id == req.project_id:
                        scoped.append(ch)
                elif (
                    req.include_global
                    and ch.scope == "global_readonly"
                    and ch.tenant_id is None
                    and ch.project_id is None
                    and ch.source_kind in GLOBAL_ALLOWED_SOURCE_KINDS
                ):
                    scoped.append(ch)

        query_text = " ".join([req.query, *req.exact_terms, *req.error_codes]).strip()
        embed_query_text = build_embedding_query_text(req.query, req.exact_terms, req.error_codes)
        qvecs, emb_mode = self.embedder.embed([embed_query_text]) if embed_query_text else ([], "none")
        rank_input = RankInput(
            query=req.query,
            chunks=scoped,
            top_k=req.top_k,
            exact_terms=req.exact_terms,
            error_codes=req.error_codes,
            source_kind_boosts=req.source_kind_boosts,
            use_mmr=req.use_mmr,
            mmr_lambda=req.mmr_lambda,
            query_vector=qvecs[0] if qvecs else None,
            embedding_mode=emb_mode,
            query_text=query_text,
        )
        hits, meta = hybrid_rank_chunks(self.settings, rank_input)
        elapsed_ms = round((perf_counter() - started) * 1000.0, 2)
        return _format_query_response(
            hits,
            meta,
            elapsed_ms=elapsed_ms,
            candidate_pool_size=len(scoped),
            include_metadata=req.include_metadata,
            scope_total_count=len(scoped) if req.include_scope_total else None,
        )

    def list_items(
        self,
        *,
        tenant_id: str,
        project_id: str,
        include_global: bool = True,
        source_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = []
            for ch in self._chunks.values():
                if source_kind and ch.source_kind != source_kind:
                    continue
                in_project = ch.scope == "project_scoped" and ch.tenant_id == tenant_id and ch.project_id == project_id
                in_global = (
                    include_global
                    and ch.scope == "global_readonly"
                    and ch.tenant_id is None
                    and ch.project_id is None
                    and ch.source_kind in GLOBAL_ALLOWED_SOURCE_KINDS
                )
                if in_project or in_global:
                    rows.append(_chunk_summary(ch))
        rows.sort(key=lambda r: (r["scope"], r["source_kind"], r["ref_id"]))
        return rows

    def delete_item(self, *, scope_key: ScopeKey, ref_id: str) -> bool:
        pk = scope_key.chunk_pk(ref_id)
        with self._lock:
            return self._chunks.pop(pk, None) is not None

    def health(self) -> dict[str, Any]:
        with self._lock:
            count = len(self._chunks)
        return {
            "status": "ok",
            "storage": "memory",
            "item_count": count,
            "embedding_configured": self.embedder.configured,
            "embedding_model": self.embedder.model_name,
            "rerank_configured": bool(self.settings.rerank_base_url),
        }


class PostgresManagedKnowledgeStore:
    """PostgreSQL store using hard SQL scope predicates + pgvector/pg_search when installed."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.embedder = EmbeddingClient(settings)
        self._flags_lock = RLock()
        self._cached_flags: tuple[bool, bool] | None = None
        self._auto_backfill_enabled = True

    def close(self) -> None:
        self.embedder.close()

    def _invalidate_extension_flags(self) -> None:
        with self._flags_lock:
            self._cached_flags = None

    def _extension_flags(self, conn) -> tuple[bool, bool]:
        with self._flags_lock:
            if self._cached_flags is not None:
                return self._cached_flags
        rows = conn.execute(
            "SELECT extname FROM pg_extension WHERE extname IN ('vector', 'pg_search')"
        ).fetchall()
        installed = {row["extname"] for row in rows}
        has_vector = "vector" in installed
        has_pg_search = "pg_search" in installed
        if has_vector:
            try:
                col_rows = conn.execute(
                    """
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'managed_knowledge_chunks'
                      AND column_name = 'embedding'
                    """
                ).fetchall()
                has_vector = bool(col_rows)
            except Exception:
                pass
        if has_pg_search:
            try:
                idx_rows = conn.execute(
                    """
                    SELECT 1 FROM pg_indexes
                    WHERE schemaname = current_schema()
                      AND tablename = 'managed_knowledge_chunks'
                      AND indexname = 'managed_knowledge_bm25_idx'
                    """
                ).fetchall()
                has_pg_search = bool(idx_rows)
            except Exception:
                pass
        with self._flags_lock:
            self._cached_flags = (has_vector, has_pg_search)
        return has_vector, has_pg_search

    def upsert_batch(
        self,
        items: list[ManagedKnowledgeItemInput],
        *,
        prune_parent_refs: list[str] = (),
    ) -> dict[str, Any]:
        digests = [item.validate_fail_closed() for item in items]
        deduped = _deduplicate_and_sort_items(items, digests)
        inserted = 0
        updated = 0
        skipped = 0
        pruned = 0

        pks = [entry[3] for entry in deduped]
        expected_model = _expected_embedding_model(self.embedder)

        # Phase 1: short read transaction to identify changed items (release DB conn before HTTP embedding!)
        with connect(self.settings) as conn:
            has_vector, _ = self._extension_flags(conn)
            has_emb_expr = (
                "(embedding IS NOT NULL)"
                if (has_vector and self.embedder.configured)
                else "(embedding_json IS NOT NULL)"
            )
            existing_rows = conn.execute(
                f"SELECT id, content_sha256, title, source_kind, metadata, parent_ref_id, "
                f"embedding_model, {has_emb_expr} AS has_embedding "
                "FROM managed_knowledge_chunks WHERE id = ANY(%s)",
                (pks,),
            ).fetchall()
            existing_by_id = {row["id"]: row for row in existing_rows}

        to_embed_indices: list[int] = []
        to_embed_texts: list[str] = []
        for idx, (item, digest, _skey, pk) in enumerate(deduped):
            old = existing_by_id.get(pk)
            if old is not None and _is_manual_overwrite_conflict(
                item,
                existing_parent_ref_id=old.get("parent_ref_id"),
                existing_source_kind=old.get("source_kind"),
            ):
                raise ManagedKnowledgeRejection(
                    "managed_source_conflict",
                    f"禁止手工词典覆盖同步托管条目：{item.ref_id}",
                    status_code=409,
                )
            if (
                old is not None
                and old["content_sha256"] == digest
                and old["title"] == item.title
                and old["source_kind"] == item.source_kind
                and (old["metadata"] or {}) == item.metadata
                and old["parent_ref_id"] == item.parent_ref_id
                and old["embedding_model"] == expected_model
                and bool(old["has_embedding"])
            ):
                skipped += 1
                continue
            to_embed_indices.append(idx)
            to_embed_texts.append(f"{item.title}\n{item.content}")

        # Phase 2: external HTTP embedding OUTSIDE any open DB transaction
        vectors, emb_mode = self.embedder.embed(to_embed_texts) if to_embed_texts else ([], "none")
        vec_by_idx = {idx: vec for idx, vec in zip(to_embed_indices, vectors)}
        use_pgvector_col = has_vector and emb_mode == "openai_compatible"
        model_tag = self.embedder.model_name if emb_mode == "openai_compatible" else emb_mode

        has_real_cursor = False
        # Phase 3: short write transaction for ownership lock check + batched upsert + pruning
        with connect(self.settings) as conn:
            has_real_cursor = hasattr(conn, "cursor")
            write_indices = [idx for idx in range(len(deduped)) if idx in vec_by_idx]
            write_pks = [deduped[idx][3] for idx in write_indices]
            locked_existing: dict[str, dict[str, Any]] = dict(existing_by_id)
            if write_pks and hasattr(conn, "cursor"):
                locked_rows = conn.execute(
                    "SELECT id, parent_ref_id, source_kind FROM managed_knowledge_chunks "
                    "WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
                    (write_pks,),
                ).fetchall()
                locked_existing = {row["id"]: row for row in locked_rows}

            incoming_by_parent: dict[tuple[ScopeKey, str], set[str]] = {}
            for item, _digest, skey, _pk in deduped:
                if item.parent_ref_id:
                    incoming_by_parent.setdefault((skey, item.parent_ref_id), set()).add(item.ref_id)

            param_rows: list[tuple[Any, ...]] = []
            for idx in write_indices:
                item, digest, skey, pk = deduped[idx]
                locked_row = locked_existing.get(pk)
                if locked_row is not None and _is_manual_overwrite_conflict(
                    item,
                    existing_parent_ref_id=locked_row.get("parent_ref_id"),
                    existing_source_kind=locked_row.get("source_kind"),
                ):
                    raise ManagedKnowledgeRejection(
                        "managed_source_conflict",
                        f"禁止手工词典覆盖同步托管条目：{item.ref_id}",
                        status_code=409,
                    )
                vec = vec_by_idx[idx]
                existed = pk in locked_existing
                if has_vector:
                    emb_json_val = None if use_pgvector_col else Jsonb(vec)
                    emb_vec_val = _vector_literal(vec) if use_pgvector_col else None
                    param_rows.append(
                        (
                            pk,
                            skey.scope,
                            skey.tenant_id,
                            skey.project_id,
                            item.source_kind,
                            item.ref_id,
                            item.parent_ref_id,
                            item.title,
                            item.content,
                            digest,
                            Jsonb(item.metadata),
                            emb_json_val,
                            emb_vec_val,
                            model_tag,
                        )
                    )
                else:
                    param_rows.append(
                        (
                            pk,
                            skey.scope,
                            skey.tenant_id,
                            skey.project_id,
                            item.source_kind,
                            item.ref_id,
                            item.parent_ref_id,
                            item.title,
                            item.content,
                            digest,
                            Jsonb(item.metadata),
                            Jsonb(vec),
                            model_tag,
                        )
                    )
                if existed:
                    updated += 1
                else:
                    inserted += 1

            if param_rows:
                if has_vector:
                    upsert_sql = """
                        INSERT INTO managed_knowledge_chunks (
                            id, scope, tenant_id, project_id, source_kind, ref_id, parent_ref_id,
                            title, content, content_sha256, metadata, embedding_json, embedding,
                            embedding_model, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s, now())
                        ON CONFLICT (scope, tenant_id, project_id, ref_id) DO UPDATE SET
                            source_kind = EXCLUDED.source_kind,
                            parent_ref_id = EXCLUDED.parent_ref_id,
                            title = EXCLUDED.title,
                            content = EXCLUDED.content,
                            content_sha256 = EXCLUDED.content_sha256,
                            metadata = EXCLUDED.metadata,
                            embedding_json = EXCLUDED.embedding_json,
                            embedding = EXCLUDED.embedding,
                            embedding_model = EXCLUDED.embedding_model,
                            updated_at = now()
                    """
                else:
                    upsert_sql = """
                        INSERT INTO managed_knowledge_chunks (
                            id, scope, tenant_id, project_id, source_kind, ref_id, parent_ref_id,
                            title, content, content_sha256, metadata, embedding_json,
                            embedding_model, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                        ON CONFLICT (scope, tenant_id, project_id, ref_id) DO UPDATE SET
                            source_kind = EXCLUDED.source_kind,
                            parent_ref_id = EXCLUDED.parent_ref_id,
                            title = EXCLUDED.title,
                            content = EXCLUDED.content,
                            content_sha256 = EXCLUDED.content_sha256,
                            metadata = EXCLUDED.metadata,
                            embedding_json = EXCLUDED.embedding_json,
                            embedding_model = EXCLUDED.embedding_model,
                            updated_at = now()
                    """
                if hasattr(conn, "cursor"):
                    with conn.cursor() as cur:
                        cur.executemany(upsert_sql, param_rows)
                else:
                    for row_params in param_rows:
                        conn.execute(upsert_sql, row_params)

            prune_set = set(prune_parent_refs)
            if prune_set:
                for (skey, parent_ref), active_refs in incoming_by_parent.items():
                    if parent_ref not in prune_set:
                        continue
                    cur = conn.execute(
                        """
                        DELETE FROM managed_knowledge_chunks
                        WHERE scope = %s AND tenant_id = %s AND project_id = %s
                          AND parent_ref_id = %s AND NOT (ref_id = ANY(%s))
                        """,
                        (skey.scope, skey.tenant_id, skey.project_id, parent_ref, list(active_refs)),
                    )
                    pruned += cur.rowcount

        # Opportunistically self-heal a small slice of previously degraded rows when embedding service is healthy.
        if has_real_cursor and emb_mode == "openai_compatible" and self.embedder.configured and self._auto_backfill_enabled:
            try:
                self.backfill_degraded_embeddings(limit=_AUTO_BACKFILL_LIMIT)
            except Exception as exc:
                logger.warning("Opportunistic embedding backfill skipped: %s", exc)

        return {
            "total": len(deduped),
            "inserted": inserted,
            "updated": updated,
            "skipped": skipped,
            "pruned": pruned,
            "embedding_mode": emb_mode,
        }

    def backfill_degraded_embeddings(self, *, limit: int = 32) -> int:
        """Re-embed chunks previously stored under lexical_hash_fallback* tags after TEI recovers."""
        if not self.embedder.configured or limit <= 0:
            return 0
        with connect(self.settings) as conn:
            has_vector, _ = self._extension_flags(conn)
            rows = conn.execute(
                """
                SELECT id, title, content, content_sha256
                FROM managed_knowledge_chunks
                WHERE embedding_model LIKE 'lexical_hash_fallback%%'
                ORDER BY updated_at ASC, id ASC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        if not rows:
            return 0
        vectors, emb_mode = self.embedder.embed([f"{r['title']}\n{r['content']}" for r in rows])
        if emb_mode != "openai_compatible" or len(vectors) != len(rows):
            return 0
        updated = 0
        with connect(self.settings) as conn:
            for row, vec in zip(rows, vectors):
                if has_vector:
                    cur = conn.execute(
                        """
                        UPDATE managed_knowledge_chunks
                        SET embedding = %s::vector,
                            embedding_json = NULL,
                            embedding_model = %s,
                            updated_at = now()
                        WHERE id = %s AND content_sha256 = %s
                        """,
                        (_vector_literal(vec), self.embedder.model_name, row["id"], row["content_sha256"]),
                    )
                else:
                    cur = conn.execute(
                        """
                        UPDATE managed_knowledge_chunks
                        SET embedding_json = %s,
                            embedding_model = %s,
                            updated_at = now()
                        WHERE id = %s AND content_sha256 = %s
                        """,
                        (Jsonb(vec), self.embedder.model_name, row["id"], row["content_sha256"]),
                    )
                updated += cur.rowcount
        return updated

    def prune_parent(
        self,
        *,
        scope_key: ScopeKey,
        parent_ref_id: str,
        active_ref_ids: list[str],
    ) -> int:
        with connect(self.settings) as conn:
            if active_ref_ids:
                cur = conn.execute(
                    """
                    DELETE FROM managed_knowledge_chunks
                    WHERE scope = %s AND tenant_id = %s AND project_id = %s
                      AND parent_ref_id = %s AND NOT (ref_id = ANY(%s))
                    """,
                    (scope_key.scope, scope_key.tenant_id, scope_key.project_id, parent_ref_id, list(active_ref_ids)),
                )
            else:
                cur = conn.execute(
                    """
                    DELETE FROM managed_knowledge_chunks
                    WHERE scope = %s AND tenant_id = %s AND project_id = %s
                      AND parent_ref_id = %s
                    """,
                    (scope_key.scope, scope_key.tenant_id, scope_key.project_id, parent_ref_id),
                )
            return cur.rowcount

    def query(self, req: QueryManagedKnowledgeRequest) -> dict[str, Any]:
        started = perf_counter()
        scope_sql, scope_params = _hard_scope_sql(
            tenant_id=req.tenant_id,
            project_id=req.project_id,
            include_global=req.include_global,
            source_kinds=req.source_kinds,
        )
        query_text = " ".join([req.query, *req.exact_terms, *req.error_codes]).strip()
        embed_query_text = build_embedding_query_text(req.query, req.exact_terms, req.error_codes)
        qvecs, emb_mode = self.embedder.embed([embed_query_text]) if embed_query_text else ([], "none")
        qvec = qvecs[0] if qvecs else None

        pg_bm25_scores: dict[str, float] | None = None
        pg_vector_scores: dict[str, float] | None = None
        recall_limit = max(req.top_k * 5, 50)
        fallback_scan_truncated = False
        scope_total_count: int | None = None

        with connect(self.settings) as conn:
            has_vector, has_pg_search = self._extension_flags(conn)

            if has_pg_search and query_text:
                try:
                    with conn.transaction():
                        bm25_rows = conn.execute(
                            f"""
                            SELECT id, paradedb.score(id) AS score
                            FROM managed_knowledge_chunks
                            WHERE ({scope_sql}) AND (content ||| %s::text OR title ||| %s::text OR ref_id ||| %s::text)
                            ORDER BY score DESC
                            LIMIT %s
                            """,
                            [*scope_params, query_text, query_text, query_text, recall_limit],
                        ).fetchall()
                    pg_bm25_scores = {row["id"]: float(row["score"]) for row in bm25_rows if row["score"]}
                except Exception as exc:
                    logger.warning(
                        "pg_search BM25 query failed (savepoint rolled back), falling back to okapi_bm25: %s",
                        exc,
                    )
                    self._invalidate_extension_flags()
                    pg_bm25_scores = None

            if has_vector and emb_mode == "openai_compatible" and qvec:
                try:
                    with conn.transaction():
                        vec_rows = conn.execute(
                            f"""
                            SELECT id, 1 - (embedding <=> %s::vector) AS score
                            FROM managed_knowledge_chunks
                            WHERE ({scope_sql}) AND embedding IS NOT NULL AND embedding_model = %s
                            ORDER BY embedding <=> %s::vector
                            LIMIT %s
                            """,
                            [
                                _vector_literal(qvec),
                                *scope_params,
                                self.embedder.model_name,
                                _vector_literal(qvec),
                                recall_limit,
                            ],
                        ).fetchall()
                    pg_vector_scores = {row["id"]: float(row["score"]) for row in vec_rows if row["score"] is not None}
                except Exception as exc:
                    logger.warning(
                        "pgvector similarity query failed (savepoint rolled back), falling back to python vector: %s",
                        exc,
                    )
                    self._invalidate_extension_flags()
                    pg_vector_scores = None

            # Collect candidate IDs across all DB channels (BM25 + pgvector + dedicated error_code + escaped exact_terms).
            candidate_ids: set[str] = set()
            if pg_bm25_scores:
                candidate_ids.update(pg_bm25_scores.keys())
            if pg_vector_scores:
                candidate_ids.update(pg_vector_scores.keys())

            cleaned_error_codes = [c.strip() for c in req.error_codes if c and c.strip()]
            if cleaned_error_codes:
                stable_playbook_refs = [f"playbook:gate-errors#{c}" for c in cleaned_error_codes]
                error_patterns = [f"%{_escape_like(c)}%" for c in cleaned_error_codes]
                try:
                    with conn.transaction():
                        err_rows = conn.execute(
                            f"""
                            SELECT id FROM managed_knowledge_chunks
                            WHERE ({scope_sql})
                              AND (
                                ref_id = ANY(%s)
                                OR ref_id ILIKE ANY(%s) ESCAPE '\\'
                                OR title ILIKE ANY(%s) ESCAPE '\\'
                                OR content ILIKE ANY(%s) ESCAPE '\\'
                              )
                            ORDER BY (ref_id = ANY(%s)) DESC, (source_kind = 'error_playbook') DESC, ref_id ASC
                            LIMIT %s
                            """,
                            [
                                *scope_params,
                                stable_playbook_refs,
                                error_patterns,
                                error_patterns,
                                error_patterns,
                                stable_playbook_refs,
                                recall_limit,
                            ],
                        ).fetchall()
                    candidate_ids.update(row["id"] for row in err_rows)
                except Exception as exc:
                    logger.warning("SQL error-code candidate recall failed: %s", exc)

            cleaned_exact_terms = [t.strip() for t in req.exact_terms if t and t.strip()]
            if cleaned_exact_terms and (pg_bm25_scores is not None or pg_vector_scores is not None or candidate_ids):
                exact_patterns = [f"%{_escape_like(t)}%" for t in cleaned_exact_terms]
                try:
                    with conn.transaction():
                        exact_rows = conn.execute(
                            f"""
                            SELECT id FROM managed_knowledge_chunks
                            WHERE ({scope_sql})
                              AND (
                                ref_id ILIKE ANY(%s) ESCAPE '\\'
                                OR title ILIKE ANY(%s) ESCAPE '\\'
                                OR content ILIKE ANY(%s) ESCAPE '\\'
                              )
                            ORDER BY ref_id ASC
                            LIMIT %s
                            """,
                            [*scope_params, exact_patterns, exact_patterns, exact_patterns, recall_limit],
                        ).fetchall()
                    candidate_ids.update(row["id"] for row in exact_rows)
                except Exception as exc:
                    logger.warning("SQL exact-term candidate recall failed: %s", exc)

            select_cols = (
                "id, scope, tenant_id, project_id, source_kind, ref_id, "
                + ("parent_ref_id, metadata, " if req.include_metadata else "")
                + "title, content, content_sha256, "
                + ("embedding::text AS embedding_vec, " if has_vector else "")
                + "embedding_json, embedding_model, updated_at"
            )

            # Candidate-ID-first fetch whenever ANY DB recall channel returned hits;
            # bounded fallback scan only when no DB channel produced candidates.
            if candidate_ids:
                rows = conn.execute(
                    f"""
                    SELECT {select_cols}
                    FROM managed_knowledge_chunks
                    WHERE ({scope_sql}) AND id = ANY(%s)
                    """,
                    [*scope_params, sorted(candidate_ids)],
                ).fetchall()
                candidate_pool_size = len(rows)
                if req.include_scope_total:
                    count_row = conn.execute(
                        f"SELECT count(*) AS n FROM managed_knowledge_chunks WHERE {scope_sql}",
                        scope_params,
                    ).fetchone()
                    scope_total_count = int(count_row["n"]) if count_row and "n" in count_row else len(rows)
            else:
                rows = conn.execute(
                    f"""
                    SELECT {select_cols}
                    FROM managed_knowledge_chunks
                    WHERE {scope_sql}
                    ORDER BY updated_at DESC, id ASC
                    LIMIT %s
                    """,
                    [*scope_params, _MAX_FALLBACK_SCAN_ROWS + 1],
                ).fetchall()
                if len(rows) > _MAX_FALLBACK_SCAN_ROWS:
                    fallback_scan_truncated = True
                    rows = rows[:_MAX_FALLBACK_SCAN_ROWS]
                candidate_pool_size = len(rows)
                if req.include_scope_total:
                    count_row = conn.execute(
                        f"SELECT count(*) AS n FROM managed_knowledge_chunks WHERE {scope_sql}",
                        scope_params,
                    ).fetchone()
                    scope_total_count = int(count_row["n"]) if count_row and "n" in count_row else len(rows)

            chunks = [_row_to_chunk(row) for row in rows]

        rank_input = RankInput(
            query=req.query,
            chunks=chunks,
            top_k=req.top_k,
            exact_terms=req.exact_terms,
            error_codes=req.error_codes,
            source_kind_boosts=req.source_kind_boosts,
            use_mmr=req.use_mmr,
            mmr_lambda=req.mmr_lambda,
            pg_bm25_scores=pg_bm25_scores,
            pg_vector_scores=pg_vector_scores,
            query_vector=qvec,
            embedding_mode=emb_mode,
            query_text=query_text,
        )
        hits, meta = hybrid_rank_chunks(self.settings, rank_input)
        if fallback_scan_truncated:
            meta["fallback_scan_truncated"] = True
        elapsed_ms = round((perf_counter() - started) * 1000.0, 2)
        return _format_query_response(
            hits,
            meta,
            elapsed_ms=elapsed_ms,
            candidate_pool_size=candidate_pool_size,
            include_metadata=req.include_metadata,
            scope_total_count=scope_total_count,
        )

    def list_items(
        self,
        *,
        tenant_id: str,
        project_id: str,
        include_global: bool = True,
        source_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        scope_sql, scope_params = _hard_scope_sql(
            tenant_id=tenant_id,
            project_id=project_id,
            include_global=include_global,
            source_kinds=[source_kind] if source_kind else None,
        )
        with connect(self.settings) as conn:
            rows = conn.execute(
                f"""
                SELECT ref_id, parent_ref_id, source_kind, scope, tenant_id, project_id,
                       title, content_sha256, length(content) AS content_length, updated_at
                FROM managed_knowledge_chunks
                WHERE {scope_sql}
                ORDER BY scope, source_kind, ref_id
                """,
                scope_params,
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            updated = row.get("updated_at")
            results.append(
                {
                    "ref_id": row["ref_id"],
                    "parent_ref_id": row.get("parent_ref_id"),
                    "source_kind": row["source_kind"],
                    "scope": row["scope"],
                    "tenant_id": row["tenant_id"] or None,
                    "project_id": row["project_id"] or None,
                    "title": row["title"],
                    "content_sha256": row["content_sha256"],
                    "content_length": int(row["content_length"]),
                    "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else updated,
                }
            )
        return results

    def delete_item(self, *, scope_key: ScopeKey, ref_id: str) -> bool:
        with connect(self.settings) as conn:
            cur = conn.execute(
                "DELETE FROM managed_knowledge_chunks WHERE scope=%s AND tenant_id=%s AND project_id=%s AND ref_id=%s",
                (scope_key.scope, scope_key.tenant_id, scope_key.project_id, ref_id),
            )
            return cur.rowcount > 0

    def health(self) -> dict[str, Any]:
        with connect(self.settings) as conn:
            has_vector, has_pg_search = self._extension_flags(conn)
            # Bounded O(1) table readability check + catalog estimate (avoids full-table count(*) every 5s).
            conn.execute("SELECT 1 FROM managed_knowledge_chunks LIMIT 1").fetchone()
            est_row = conn.execute(
                "SELECT GREATEST(reltuples::bigint, 0) AS n FROM pg_class WHERE oid = to_regclass('managed_knowledge_chunks')"
            ).fetchone()
            approx_count = int(est_row["n"]) if est_row and est_row.get("n") is not None else 0
        return {
            "status": "ok",
            "storage": "postgres",
            "extensions": {"vector": has_vector, "pg_search": has_pg_search},
            "item_count_estimate": approx_count,
            "embedding_configured": self.embedder.configured,
            "embedding_model": self.embedder.model_name,
            "rerank_configured": bool(self.settings.rerank_base_url),
        }


def _hard_scope_sql(
    *,
    tenant_id: str,
    project_id: str,
    include_global: bool,
    source_kinds: list[str] | None,
) -> tuple[str, list[Any]]:
    clauses = ["(scope = 'project_scoped' AND tenant_id = %s AND project_id = %s)"]
    params: list[Any] = [tenant_id, project_id]
    if include_global:
        clauses.append(
            "(scope = 'global_readonly' AND tenant_id = '' AND project_id = '' "
            "AND source_kind = ANY(%s))"
        )
        params.append(sorted(GLOBAL_ALLOWED_SOURCE_KINDS))
    sql = "(" + " OR ".join(clauses) + ")"
    if source_kinds:
        sql = f"({sql}) AND source_kind = ANY(%s)"
        params.append(list(source_kinds))
    return sql, params


def _row_to_chunk(row: dict[str, Any]) -> StoredChunk:
    embedding = _parse_pgvector_text(row.get("embedding_vec"))
    if embedding is None:
        emb_raw = row.get("embedding_json")
        embedding = tuple(float(v) for v in emb_raw) if isinstance(emb_raw, list) else None
    updated = row.get("updated_at")
    return StoredChunk(
        id=row["id"],
        scope=row["scope"],
        tenant_id=row["tenant_id"] or None,
        project_id=row["project_id"] or None,
        source_kind=row["source_kind"],
        ref_id=row["ref_id"],
        parent_ref_id=row.get("parent_ref_id"),
        title=row["title"],
        content=row["content"],
        content_sha256=row["content_sha256"],
        metadata=dict(row.get("metadata") or {}),
        embedding=embedding,
        embedding_model=row.get("embedding_model"),
        updated_at=updated.isoformat() if hasattr(updated, "isoformat") else updated,
    )


def _chunk_summary(ch: StoredChunk) -> dict[str, Any]:
    return {
        "ref_id": ch.ref_id,
        "parent_ref_id": ch.parent_ref_id,
        "source_kind": ch.source_kind,
        "scope": ch.scope,
        "tenant_id": ch.tenant_id,
        "project_id": ch.project_id,
        "title": ch.title,
        "content_sha256": ch.content_sha256,
        "content_length": len(ch.content),
        "updated_at": ch.updated_at,
    }


def _format_query_response(
    hits,
    meta: dict[str, Any],
    *,
    elapsed_ms: float,
    candidate_pool_size: int,
    include_metadata: bool = False,
    scope_total_count: int | None = None,
) -> dict[str, Any]:
    items = []
    for hit in hits:
        entry: dict[str, Any] = {
            "ref_id": hit.chunk.ref_id,
            "source_kind": hit.chunk.source_kind,
            "scope": hit.chunk.scope,
            "tenant_id": hit.chunk.tenant_id,
            "project_id": hit.chunk.project_id,
            "title": hit.chunk.title,
            "content": hit.chunk.content,
            "content_sha256": hit.chunk.content_sha256,
            "score": round(hit.score, 6),
            "matched_terms": list(hit.matched_terms),
            "routes": list(hit.routes),
        }
        if include_metadata:
            entry["parent_ref_id"] = hit.chunk.parent_ref_id
            entry["metadata"] = dict(hit.chunk.metadata)
            entry["score_breakdown"] = {
                "bm25": round(hit.bm25_score, 6),
                "vector": round(hit.vector_score, 6),
                "exact": round(hit.exact_score, 6),
                "rerank": round(hit.rerank_score, 6) if hit.rerank_score is not None else None,
            }
        items.append(entry)
    resp: dict[str, Any] = {
        "items": items,
        "retrieval_ms": elapsed_ms,
        "candidate_pool_size": candidate_pool_size,
        **meta,
    }
    if scope_total_count is not None:
        resp["scope_total_count"] = scope_total_count
    return resp


def get_managed_store(app) -> InMemoryManagedKnowledgeStore | PostgresManagedKnowledgeStore:
    store = getattr(app.state, "managed_knowledge_store", None)
    if store is None:
        settings: Settings = app.state.settings
        if settings.managed_knowledge_storage == "memory":
            store = InMemoryManagedKnowledgeStore(settings)
        else:
            store = PostgresManagedKnowledgeStore(settings)
        app.state.managed_knowledge_store = store
    return store


def close_managed_store(app) -> None:
    store = getattr(app.state, "managed_knowledge_store", None)
    if store is not None and hasattr(store, "close"):
        try:
            store.close()
        except Exception:
            pass
    close_rerank_clients()
