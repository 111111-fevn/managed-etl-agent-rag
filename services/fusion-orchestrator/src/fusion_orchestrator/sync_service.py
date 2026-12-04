"""Incremental cursor-managed knowledge synchronization from ETL control plane to RAG."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import tempfile
from threading import Lock
from time import perf_counter
from typing import Any, Iterator

import anyio

from .clients import EtlControlPlaneClient, ProjectContext, RagKnowledgeClient
from .config import Settings
from .splitter import load_glossary_bundle, split_export_item

try:  # POSIX cross-process file lock
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore

try:  # Windows cross-process byte-range file lock
    import msvcrt  # type: ignore
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore

logger = logging.getLogger(__name__)

ALL_EXPORT_KINDS = ("metadata_profiles", "frozen_versions", "gate_rules")
_ALL_CURSOR_KEY = "__all__"
_GLOSSARY_GROUP_KEY = "glossaries"
_MAX_PRUNE_ACTIVE_REFS = 5000


def _parse_utc_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _apply_lookback(cursor: str | None, lookback_seconds: int) -> str | None:
    if not cursor or lookback_seconds <= 0:
        return cursor
    parsed = _parse_utc_iso(cursor)
    if parsed is None:
        return cursor
    return _format_utc_iso(parsed - timedelta(seconds=lookback_seconds))


def _min_cursor(cursors: list[str | None]) -> str | None:
    if not cursors or any(c is None for c in cursors):
        return None
    parsed_pairs: list[tuple[datetime, str]] = []
    for raw in cursors:
        assert raw is not None
        dt = _parse_utc_iso(raw)
        if dt is None:
            return min(str(c) for c in cursors if c is not None)
        parsed_pairs.append((dt, raw))
    parsed_pairs.sort(key=lambda pair: pair[0])
    return _format_utc_iso(parsed_pairs[0][0])


def _max_cursor(cursors: list[str | None]) -> str | None:
    non_null = [c for c in cursors if c]
    if not non_null:
        return None
    parsed_pairs: list[tuple[datetime, str]] = []
    for raw in non_null:
        dt = _parse_utc_iso(raw)
        if dt is not None:
            parsed_pairs.append((dt, raw))
    if not parsed_pairs:
        return max(non_null)
    parsed_pairs.sort(key=lambda pair: pair[0])
    return _format_utc_iso(parsed_pairs[-1][0])


@dataclass(frozen=True)
class _ParentGroupKey:
    scope: str
    tenant_id: str
    project_id: str
    parent_ref_id: str

    @classmethod
    def from_item(cls, item: dict[str, Any], parent_ref_id: str | None = None) -> "_ParentGroupKey":
        scope = str(item.get("scope") or "")
        t_key = str(item.get("tenant_id") or "") if scope == "project_scoped" else ""
        p_key = str(item.get("project_id") or "") if scope == "project_scoped" else ""
        parent = str(parent_ref_id if parent_ref_id is not None else (item.get("parent_ref_id") or ""))
        return cls(scope=scope, tenant_id=t_key, project_id=p_key, parent_ref_id=parent)

    def to_dict(self) -> dict[str, str]:
        return {
            "scope": self.scope,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "parent_ref_id": self.parent_ref_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "_ParentGroupKey | None":
        scope = str(data.get("scope") or "")
        parent_ref_id = str(data.get("parent_ref_id") or "")
        if scope not in ("project_scoped", "global_readonly") or not parent_ref_id:
            return None
        t_key = str(data.get("tenant_id") or "") if scope == "project_scoped" else ""
        p_key = str(data.get("project_id") or "") if scope == "project_scoped" else ""
        return cls(scope=scope, tenant_id=t_key, project_id=p_key, parent_ref_id=parent_ref_id)


@dataclass(frozen=True)
class _PreparedSync:
    grouped: dict[_ParentGroupKey, list[dict[str, Any]]]
    prune_target_keys: frozenset[_ParentGroupKey]
    observed_parents_by_group: dict[str, set[_ParentGroupKey]]
    failed_glossary_parents: frozenset[str]
    chunks_prepared: int
    glossary_count: int
    skipped_secret_items: int


def _plan_upsert_batches(
    prepared: _PreparedSync,
    *,
    batch_size: int = 100,
) -> tuple[
    list[tuple[list[dict[str, Any]], list[str]]],
    list[tuple[_ParentGroupKey, list[dict[str, Any]]]],
    list[_ParentGroupKey],
]:
    """Pack parent groups into bounded upsert batches without splitting any parent across batches."""
    normal_batches: list[tuple[list[dict[str, Any]], list[str]]] = []
    oversized_groups: list[tuple[_ParentGroupKey, list[dict[str, Any]]]] = []

    current_batch: list[dict[str, Any]] = []
    current_prune_parents: dict[str, tuple[str, str, str]] = {}

    def _flush() -> None:
        if current_batch:
            normal_batches.append((list(current_batch), sorted(current_prune_parents.keys())))
            current_batch.clear()
            current_prune_parents.clear()

    for gkey, group_chunks in prepared.grouped.items():
        if len(group_chunks) > batch_size:
            oversized_groups.append((gkey, group_chunks))
            continue
        needs_prune = gkey in prepared.prune_target_keys and bool(gkey.parent_ref_id)
        scope_triple = (gkey.scope, gkey.tenant_id, gkey.project_id)
        # Flush before adding if batch overflows OR if another scope already uses the same parent_ref_id.
        parent_collision = (
            needs_prune
            and gkey.parent_ref_id in current_prune_parents
            and current_prune_parents[gkey.parent_ref_id] != scope_triple
        )
        if current_batch and (len(current_batch) + len(group_chunks) > batch_size or parent_collision):
            _flush()
        current_batch.extend(group_chunks)
        if needs_prune:
            current_prune_parents[gkey.parent_ref_id] = scope_triple
    _flush()

    empty_prune_targets = [
        gkey
        for gkey in prepared.prune_target_keys
        if gkey.parent_ref_id and gkey not in prepared.grouped
    ]
    return normal_batches, oversized_groups, empty_prune_targets


class SyncCursorStore:
    """Persists per-(tenant_id, project_id, kind) incremental cursors and managed parents atomically."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = Lock()

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        if fcntl is not None:
            with open(lock_path, "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            return
        if msvcrt is not None:
            with open(lock_path, "a+b") as lock_fh:
                lock_fh.seek(0, os.SEEK_END)
                if lock_fh.tell() == 0:
                    lock_fh.write(b"0")
                    lock_fh.flush()
                lock_fh.seek(0)
                locked = False
                try:
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
                    locked = True
                except OSError:
                    locked = False
                try:
                    yield
                finally:
                    if locked:
                        try:
                            lock_fh.seek(0)
                            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
            return
        yield

    def check_writable(self) -> None:
        """Verify the cursor directory is writable BEFORE mutating RAG storage."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, probe_name = tempfile.mkstemp(prefix=f".{self.path.name}.probe.", suffix=".tmp", dir=str(self.path.parent))
        try:
            os.close(fd)
        finally:
            try:
                os.unlink(probe_name)
            except OSError:
                pass

    def _read_all(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            raw = self.path.read_text(encoding="utf-8")
            if not raw.strip():
                return {}
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            backup = self.path.with_name(f"{self.path.name}.corrupt.{int(datetime.now(timezone.utc).timestamp())}")
            try:
                os.replace(self.path, backup)
                logger.error("Corrupted cursor file moved to %s (%s)", backup, exc)
            except OSError:
                logger.error("Failed reading cursor file %s (%s)", self.path, exc)
            return {}

    def _write_all(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def get_cursor(self, tenant_id: str, project_id: str, kinds: list[str] | None = None) -> str | None:
        with self._lock:
            entry = self._read_all().get(f"{tenant_id}:{project_id}")
            if not isinstance(entry, dict):
                return None
            cursors = entry.get("cursors")
            if not isinstance(cursors, dict):
                legacy = entry.get("next_cursor")
                return legacy if kinds is None else None
            if not kinds:
                return cursors.get(_ALL_CURSOR_KEY) or entry.get("next_cursor")
            kind_cursors = [cursors.get(k) for k in kinds]
            return _min_cursor(kind_cursors)

    def get_kind_cursors(self, tenant_id: str, project_id: str, kinds: list[str]) -> dict[str, str | None]:
        with self._lock:
            entry = self._read_all().get(f"{tenant_id}:{project_id}")
            if not isinstance(entry, dict):
                return {k: None for k in kinds}
            cursors = entry.get("cursors")
            if not isinstance(cursors, dict):
                return {k: None for k in kinds}
            return {k: cursors.get(k) for k in kinds}

    def get_managed_parents(self, tenant_id: str, project_id: str) -> dict[str, set[_ParentGroupKey]]:
        with self._lock:
            entry = self._read_all().get(f"{tenant_id}:{project_id}")
            if not isinstance(entry, dict):
                return {}
            raw_groups = entry.get("managed_parents")
            if not isinstance(raw_groups, dict):
                return {}
            result: dict[str, set[_ParentGroupKey]] = {}
            for group_name, items in raw_groups.items():
                if not isinstance(items, list):
                    continue
                parsed: set[_ParentGroupKey] = set()
                for item in items:
                    if isinstance(item, dict):
                        gkey = _ParentGroupKey.from_dict(item)
                        if gkey is not None:
                            parsed.add(gkey)
                result[str(group_name)] = parsed
            return result

    def save_cursor(
        self,
        tenant_id: str,
        project_id: str,
        cursor: str | None,
        summary: dict[str, Any],
        kinds: list[str] | None = None,
    ) -> None:
        per_kind = {kind: cursor for kind in (kinds or ALL_EXPORT_KINDS)}
        self.save_sync_state(
            tenant_id=tenant_id,
            project_id=project_id,
            kind_cursors=per_kind,
            summary=summary,
            full_kinds=kinds is None,
        )

    def save_sync_state(
        self,
        *,
        tenant_id: str,
        project_id: str,
        kind_cursors: dict[str, str | None],
        summary: dict[str, Any],
        full_kinds: bool = False,
        managed_parents_updates: dict[str, set[_ParentGroupKey]] | None = None,
        replace_groups: set[str] | None = None,
    ) -> None:
        with self._lock, self._file_lock():
            data = self._read_all()
            key = f"{tenant_id}:{project_id}"
            existing = data.get(key) if isinstance(data.get(key), dict) else {}
            cursors = dict(existing.get("cursors") or {})
            if _ALL_CURSOR_KEY not in cursors and existing.get("next_cursor") is not None:
                cursors[_ALL_CURSOR_KEY] = existing.get("next_cursor")

            for kind, cur_val in kind_cursors.items():
                cursors[kind] = cur_val

            if full_kinds:
                global_cursor = _min_cursor([cursors.get(k) for k in ALL_EXPORT_KINDS]) or _max_cursor(
                    list(kind_cursors.values())
                )
                cursors[_ALL_CURSOR_KEY] = global_cursor
            else:
                global_cursor = cursors.get(_ALL_CURSOR_KEY)

            stored_parents: dict[str, list[dict[str, str]]] = {}
            raw_existing_parents = existing.get("managed_parents")
            if isinstance(raw_existing_parents, dict):
                for gname, plist in raw_existing_parents.items():
                    if isinstance(plist, list):
                        stored_parents[str(gname)] = list(plist)

            if managed_parents_updates:
                for gname, gkeys in managed_parents_updates.items():
                    if replace_groups and gname in replace_groups:
                        merged = set(gkeys)
                    else:
                        merged = set(gkeys)
                        for prev in stored_parents.get(gname, []):
                            parsed = _ParentGroupKey.from_dict(prev)
                            if parsed is not None:
                                merged.add(parsed)
                    stored_parents[gname] = [
                        g.to_dict()
                        for g in sorted(merged, key=lambda x: (x.scope, x.tenant_id, x.project_id, x.parent_ref_id))
                    ]

            data[key] = {
                "tenant_id": tenant_id,
                "project_id": project_id,
                "next_cursor": global_cursor,
                "cursors": cursors,
                "managed_parents": stored_parents,
                "last_synced_at": datetime.now(timezone.utc).isoformat(),
                "last_summary": summary,
            }
            self._write_all(data)


class KnowledgeSyncService:
    def __init__(
        self,
        settings: Settings,
        etl_client: EtlControlPlaneClient,
        rag_client: RagKnowledgeClient,
        cursor_store: SyncCursorStore | None = None,
    ):
        self.settings = settings
        self.etl_client = etl_client
        self.rag_client = rag_client
        self.cursor_store = cursor_store or SyncCursorStore(settings.fusion_sync_state_path)
        self._locks_guard = Lock()
        self._async_locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _project_async_lock(self, tenant_id: str, project_id: str) -> asyncio.Lock:
        key = (tenant_id, project_id)
        with self._locks_guard:
            lock = self._async_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._async_locks[key] = lock
            return lock

    def _prepare_chunks(
        self,
        *,
        exported_by_kind: dict[str, dict[str, Any]],
        tenant_id: str,
        project_id: str,
        include_glossaries: bool,
        full_refresh: bool,
        previous_managed_parents: dict[str, set[_ParentGroupKey]],
    ) -> _PreparedSync:
        upsert_items: list[dict[str, Any]] = []
        prune_target_keys: set[_ParentGroupKey] = set()
        observed_parents_by_group: dict[str, set[_ParentGroupKey]] = {}
        skipped_secret_items = 0

        for kind, exported in exported_by_kind.items():
            kind_parents: set[_ParentGroupKey] = set()
            for item in exported.get("items") or []:
                chunks, parents = split_export_item(item, max_chars=self.settings.fusion_max_content_chars)
                for chunk in chunks:
                    # splitter._make_upsert already screened raw untruncated ref_id/parent_ref_id/title/content/metadata.
                    if chunk.pop("_secret_detected", False):
                        skipped_secret_items += 1
                        continue
                    upsert_items.append(chunk)
                for parent in parents:
                    if parent:
                        pkey = _ParentGroupKey.from_item(item, parent_ref_id=parent)
                        prune_target_keys.add(pkey)
                        kind_parents.add(pkey)
            observed_parents_by_group[kind] = kind_parents
            if full_refresh:
                for vanished in previous_managed_parents.get(kind, set()) - kind_parents:
                    prune_target_keys.add(vanished)

        glossary_count = 0
        failed_glossary_parents: set[str] = set()
        if include_glossaries:
            glossaries, parsed_file_parents, failed_file_parents = load_glossary_bundle(
                self.settings.fusion_glossary_dir,
                tenant_id=tenant_id,
                project_id=project_id,
                max_chars=self.settings.fusion_max_content_chars,
            )
            failed_glossary_parents = set(failed_file_parents)
            glossary_count = len(glossaries)
            upsert_items.extend(glossaries)

            glossary_parents: set[_ParentGroupKey] = set()
            for item in glossaries:
                if item.get("parent_ref_id"):
                    gkey = _ParentGroupKey.from_item(item)
                    prune_target_keys.add(gkey)
                    glossary_parents.add(gkey)

            # Validly parsed empty glossary files (e.g. `[]`) prune their previous chunks; corrupted files are kept.
            prev_glossary_parents = previous_managed_parents.get(_GLOSSARY_GROUP_KEY, set())
            for prev_gkey in prev_glossary_parents:
                if prev_gkey.parent_ref_id in failed_glossary_parents:
                    glossary_parents.add(prev_gkey)
                    continue
                if prev_gkey not in glossary_parents and (
                    full_refresh or prev_gkey.parent_ref_id in parsed_file_parents
                ):
                    prune_target_keys.add(prev_gkey)

            # Even without prior state, a validly parsed empty glossary file prunes any stale project_scoped chunks.
            for parsed_parent in parsed_file_parents:
                proj_key = _ParentGroupKey(
                    scope="project_scoped",
                    tenant_id=tenant_id,
                    project_id=project_id,
                    parent_ref_id=parsed_parent,
                )
                if proj_key not in glossary_parents and full_refresh:
                    prune_target_keys.add(proj_key)

            observed_parents_by_group[_GLOSSARY_GROUP_KEY] = glossary_parents

        grouped: dict[_ParentGroupKey, list[dict[str, Any]]] = {}
        for chunk in upsert_items:
            grouped.setdefault(_ParentGroupKey.from_item(chunk), []).append(chunk)

        return _PreparedSync(
            grouped=grouped,
            prune_target_keys=frozenset(prune_target_keys),
            observed_parents_by_group=observed_parents_by_group,
            failed_glossary_parents=frozenset(failed_glossary_parents),
            chunks_prepared=len(upsert_items),
            glossary_count=glossary_count,
            skipped_secret_items=skipped_secret_items,
        )

    async def _reconcile_huge_parent(
        self,
        *,
        gkey: _ParentGroupKey,
        active_ref_ids: set[str],
        request_id: str | None,
    ) -> int:
        """Reconcile parents exceeding /prune max_length=5000 by diffing existing refs and deleting stale ones."""
        listed = await self.rag_client.alist_items(
            tenant_id=gkey.tenant_id or "__global__",
            project_id=gkey.project_id or "__global__",
            include_global=(gkey.scope == "global_readonly"),
            request_id=request_id,
        )
        pruned = 0
        for row in listed.get("items") or []:
            if (
                row.get("scope") == gkey.scope
                and (row.get("tenant_id") or "") == gkey.tenant_id
                and (row.get("project_id") or "") == gkey.project_id
                and row.get("parent_ref_id") == gkey.parent_ref_id
                and row.get("ref_id") not in active_ref_ids
            ):
                del_res = await self.rag_client.adelete_item(
                    ref_id=str(row["ref_id"]),
                    scope=gkey.scope,
                    tenant_id=gkey.tenant_id or None,
                    project_id=gkey.project_id or None,
                    request_id=request_id,
                )
                if del_res.get("deleted"):
                    pruned += 1
        return pruned

    async def async_sync_project(
        self,
        ctx: ProjectContext,
        *,
        kinds: list[str] | None = None,
        full_refresh: bool = False,
        include_glossaries: bool = True,
    ) -> dict[str, Any]:
        async with self._project_async_lock(ctx.tenant_id, ctx.project_id):
            started = perf_counter()
            # Fail fast if cursor volume/directory is unwritable BEFORE mutating RAG storage.
            await anyio.to_thread.run_sync(self.cursor_store.check_writable)

            normalized_kinds = list(dict.fromkeys(kinds)) if kinds else None
            target_kinds = list(normalized_kinds or ALL_EXPORT_KINDS)

            prev_kind_cursors = (
                {k: None for k in target_kinds}
                if full_refresh
                else await anyio.to_thread.run_sync(
                    self.cursor_store.get_kind_cursors, ctx.tenant_id, ctx.project_id, target_kinds
                )
            )
            previous_managed_parents = await anyio.to_thread.run_sync(
                self.cursor_store.get_managed_parents, ctx.tenant_id, ctx.project_id
            )

            # Export each kind independently so one kind's high watermark never masks late commits in another kind.
            lookback_sec = self.settings.fusion_sync_lookback_seconds
            exported_by_kind: dict[str, dict[str, Any]] = {}
            next_kind_cursors: dict[str, str | None] = {}
            exported_counts: dict[str, int] = {}
            total_raw_items = 0

            for kind in target_kinds:
                raw_prev = prev_kind_cursors.get(kind)
                effective_after = _apply_lookback(raw_prev, lookback_sec)
                exported = await self.etl_client.aexport_knowledge(
                    ctx,
                    kinds=[kind],
                    updated_after=effective_after,
                )
                exported_by_kind[kind] = exported
                kind_items = exported.get("items") or []
                total_raw_items += len(kind_items)
                for c_key, c_val in (exported.get("counts") or {}).items():
                    exported_counts[c_key] = exported_counts.get(c_key, 0) + int(c_val)
                item_max = _max_cursor([str(it.get("updated_at") or "") for it in kind_items if it.get("updated_at")])
                candidate_cursor = item_max or exported.get("next_cursor")
                next_kind_cursors[kind] = _max_cursor([raw_prev, candidate_cursor]) or raw_prev

            prepared = self._prepare_chunks(
                exported_by_kind=exported_by_kind,
                tenant_id=ctx.tenant_id,
                project_id=ctx.project_id,
                include_glossaries=include_glossaries,
                full_refresh=full_refresh,
                previous_managed_parents=previous_managed_parents,
            )

            batch_size = 100
            normal_batches, oversized_groups, empty_prune_targets = _plan_upsert_batches(
                prepared, batch_size=batch_size
            )
            upsert_totals = {"total": 0, "inserted": 0, "updated": 0, "skipped": 0, "pruned": 0}
            embedding_mode = "none"

            def _accumulate(res: dict[str, Any]) -> None:
                nonlocal embedding_mode
                for key in upsert_totals:
                    upsert_totals[key] += int(res.get(key, 0))
                embedding_mode = res.get("embedding_mode", embedding_mode)

            for batch_items, prune_refs in normal_batches:
                _accumulate(
                    await self.rag_client.aupsert(
                        batch_items,
                        prune_parent_refs=prune_refs,
                        request_id=ctx.request_id,
                    )
                )

            for gkey, group_chunks in oversized_groups:
                for offset in range(0, len(group_chunks), batch_size):
                    _accumulate(
                        await self.rag_client.aupsert(
                            group_chunks[offset : offset + batch_size],
                            prune_parent_refs=[],
                            request_id=ctx.request_id,
                        )
                    )
                if gkey in prepared.prune_target_keys and gkey.parent_ref_id:
                    active_refs = [c["ref_id"] for c in group_chunks]
                    if len(active_refs) <= _MAX_PRUNE_ACTIVE_REFS:
                        prune_res = await self.rag_client.aprune(
                            scope=gkey.scope,
                            tenant_id=gkey.tenant_id or None,
                            project_id=gkey.project_id or None,
                            parent_ref_id=gkey.parent_ref_id,
                            active_ref_ids=active_refs,
                            request_id=ctx.request_id,
                        )
                        upsert_totals["pruned"] += int(prune_res.get("pruned", 0))
                    else:
                        upsert_totals["pruned"] += await self._reconcile_huge_parent(
                            gkey=gkey,
                            active_ref_ids=set(active_refs),
                            request_id=ctx.request_id,
                        )

            for gkey in empty_prune_targets:
                prune_res = await self.rag_client.aprune(
                    scope=gkey.scope,
                    tenant_id=gkey.tenant_id or None,
                    project_id=gkey.project_id or None,
                    parent_ref_id=gkey.parent_ref_id,
                    active_ref_ids=[],
                    request_id=ctx.request_id,
                )
                upsert_totals["pruned"] += int(prune_res.get("pruned", 0))

            previous_cursor = _min_cursor([prev_kind_cursors.get(k) for k in target_kinds])
            next_cursor = _min_cursor([next_kind_cursors.get(k) for k in target_kinds]) or _max_cursor(
                list(next_kind_cursors.values())
            )
            elapsed_ms = round((perf_counter() - started) * 1000.0, 2)
            report = {
                "tenant_id": ctx.tenant_id,
                "project_id": ctx.project_id,
                "kinds": normalized_kinds,
                "full_refresh": full_refresh,
                "previous_cursor": previous_cursor,
                "next_cursor": next_cursor,
                "kind_cursors": next_kind_cursors,
                "exported_counts": exported_counts,
                "exported_raw_items": total_raw_items,
                "glossary_items_loaded": prepared.glossary_count,
                "chunks_prepared": prepared.chunks_prepared,
                "skipped_secret_items": prepared.skipped_secret_items,
                "rag_upsert": upsert_totals,
                "embedding_mode": embedding_mode,
                "elapsed_ms": elapsed_ms,
            }
            replace_groups: set[str] = set()
            if full_refresh:
                replace_groups.update(target_kinds)
            if include_glossaries:
                replace_groups.add(_GLOSSARY_GROUP_KEY)

            await anyio.to_thread.run_sync(
                lambda: self.cursor_store.save_sync_state(
                    tenant_id=ctx.tenant_id,
                    project_id=ctx.project_id,
                    kind_cursors=next_kind_cursors,
                    summary=report,
                    full_kinds=normalized_kinds is None,
                    managed_parents_updates=prepared.observed_parents_by_group,
                    replace_groups=replace_groups,
                )
            )
            return report
