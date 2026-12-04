"""Source-owned connections, per-task execution guard and full-manifest publication."""
from contextlib import contextmanager
from dataclasses import asdict, replace
from importlib import import_module
import hashlib
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.models.embedding import (EmbeddingMetadata, EmbeddingRoleConfig, IndexSchemeVersion,
                                  LogicalIndexIdentity, canonical_json, scheme_from_metadata)
from app.models.db.pgvector import PhysicalIndexConfig
from app.models.deadline import current_deadline
from ..db import connect
from ..models import ModelError, embedding_profile_fingerprint
from .access import capture_active
from .ingestion import count_tokens, tokenizer_revision

retrieval = import_module("app.modules.4_retrievalAndFusion")
indexing = import_module("app.modules.3_embeddingAndIndexing")


class FAQIndexPreparationFailed(RuntimeError):
    """FAQ resources could not be prepared; the active snapshot remains valid."""


class TaskGuardBusy(RuntimeError):
    """Another live executor holds this task's session guard."""


@contextmanager
def task_guard(settings, task_id):
    """Per-task PostgreSQL session guard, held by a dedicated connection.

    It fences source execution for one task across restart and takeover, and is
    shared by the worker, post-cancel retry and manual adjudication. It is taken
    before any platform lock, so lock order stays task guard -> KB guard.
    """
    key = int.from_bytes(hashlib.sha256(f"knowledge-task:{task_id}".encode()).digest()[:8], "big", signed=True)
    with psycopg.connect(settings.database_url, autocommit=True) as guard:
        if not guard.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()[0]:
            raise TaskGuardBusy("another executor holds this task guard")
        try:
            yield guard
        finally:
            guard.execute("SELECT pg_advisory_unlock(%s)", (key,))


class PlatformEmbeddingAdapter(indexing.EmbeddingAdapter):
    supports_request_metadata = True
    supports_deadline = True
    supports_status_query = False

    def __init__(self, runtime, settings, *, task_id=None, receipt_sink=None, profile=None):
        self.runtime, self.settings, self.task_id = runtime, settings, task_id
        self.receipt_sink = receipt_sink
        # Adjudication and recovery rebuild the scheme from the profile frozen at
        # accept; the current active configuration never substitutes for it.
        profile = profile if profile is not None else runtime.profile()
        profile_id = embedding_profile_fingerprint(profile)
        token_revision = tokenizer_revision(settings)
        encoder = f"openai-compatible:{profile_id}"
        self.metadata = EmbeddingMetadata(
            provider="openai-compatible", model=profile["model"],
            model_revision=f"{settings.knowledge_deployment_revision}:{profile_id}",
            dimensions=profile["dimension"], normalization="unit",
            chunking_policy=f"txt-tokens480-v1:{token_revision}",
            document_role=EmbeddingRoleConfig("document", encoder, tokenizer_policy=f"bge-m3-512:{token_revision}"),
            query_role=EmbeddingRoleConfig("query", encoder, tokenizer_policy=f"bge-m3-512:{token_revision}"))
        self.token_counter = lambda text: count_tokens(settings, text)

    def embed_request(self, request, *, remaining=None):
        if remaining is not None:
            remaining.check()
        self.runtime.profile()  # Configuration rejection is known before sending.
        for text in request.prepared_texts:
            if self.token_counter(text) > 512:
                raise indexing.ProviderError("failed", "input_token_limit", "输入超过模型 token 上限")
        try:
            result = self.runtime.embed(list(request.prepared_texts), remaining=remaining.remaining() if remaining else None)
            receipt = asdict(result.receipt)
            if self.receipt_sink:
                self.receipt_sink(request.request_id, receipt)
            else:
                with connect(self.settings) as db:
                    db.execute("INSERT INTO knowledge_model_receipts(source_request_id,task_id,receipt) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                               (request.request_id, self.task_id, Jsonb(receipt)))
            return [tuple(vector) for vector in result.vectors]
        except Exception as exc:
            # Sending or persisting its receipt can fail after inference has been charged.
            code = exc.code if isinstance(exc, ModelError) else "model_receipt_unpersisted"
            raise indexing.ProviderError("unknown", code, "模型请求结果未确定") from None


class SourceIndex:
    def __init__(self, settings, *, adapter_for_scheme=None):
        self.settings = settings
        self.store = retrieval.PostgresFAQBM25RetrievalStore(settings.database_url, schema="retrieval",
                                                          adapter_for_scheme=adapter_for_scheme)

    def migrate(self):
        self.store.migrate()

    def pin_active(self, db, identity, kb_id="default"):
        return capture_active(db, identity, kb_id)

    def source_scope(self, active):
        if active.active_snapshot_id is None:
            return None
        return self.store.pin((active.knowledge_base_id,),
            authorization=retrieval.AuthorizationScope((active.knowledge_base_id,),
                document_ids={active.knowledge_base_id: tuple(active.published_versions)},
                faq_item_ids={active.knowledge_base_id: tuple(active.faq_versions)}),
            snapshot_ids={active.knowledge_base_id: active.active_snapshot_id})

    def read(self, identity, *, scope):
        return self.store.read(identity, scope=scope)

    def read_many(self, identities, *, scope):
        identities = tuple(identities)
        if not identities or scope is None:
            return [None] * len(identities)
        allowed_docs = {
            kb: set(docs)
            for kb, docs in scope.authorization.document_ids.items()
            if docs is not None
        }
        doc_by_kb: dict[str, dict[str, object]] = {}
        faq_by_kb: dict[str, dict[str, object]] = {}
        for identity in identities:
            kb = identity.knowledge_base_id
            if kb not in scope.snapshots or kb not in scope.authorization.knowledge_base_ids:
                continue
            if isinstance(identity, retrieval.FAQIdentity):
                faq_by_kb.setdefault(kb, {})[identity.key] = identity
            else:
                documents = allowed_docs.get(kb)
                if documents is not None and identity.document_id not in documents:
                    continue
                doc_by_kb.setdefault(kb, {})[identity.key] = identity
        if not doc_by_kb and not faq_by_kb:
            return [None] * len(identities)
        found = {}
        with self.store._transaction() as cursor:
            loaded_snapshots = {
                kb: self.store._load_snapshot(cursor, kb, scope.snapshots[kb], published=True)
                for kb in (set(doc_by_kb) | set(faq_by_kb))
            }
            for kb, keyed in doc_by_kb.items():
                predicate, parameters = self.store.scope_predicate(scope, kb)
                cursor.execute(
                    f"SELECT c.evidence_key, c.body, c.source, c.metadata, c.parent_key "
                    f"FROM {self.store._namespace}.content c JOIN {self.store._namespace}.snapshot_members m "
                    "ON m.evidence_key=c.evidence_key AND m.knowledge_base_id=c.knowledge_base_id "
                    "WHERE m.knowledge_base_id=%s AND m.snapshot_id=%s AND c.evidence_key=ANY(%s::text[]) AND ("
                    + predicate + ")",
                    [kb, loaded_snapshots[kb].snapshot_id, list(keyed), *parameters],
                )
                for key, body, source, metadata, parent_key in cursor.fetchall():
                    found[key] = retrieval.ContentRecord(
                        keyed[key], body, source, metadata,
                        retrieval.EvidenceIdentity.from_key(parent_key) if parent_key else None,
                    )
            for kb, keyed in faq_by_kb.items():
                predicate, params = self.store.faq_scope_predicate(scope, kb)
                cursor.execute(
                    f"SELECT f.evidence_key, f.standard_question, f.similar_questions, f.answer, f.conditions, f.source "
                    f"FROM {self.store._namespace}.faq_items f JOIN {self.store._namespace}.faq_snapshot_members m "
                    "ON m.knowledge_base_id=f.knowledge_base_id AND m.evidence_key=f.evidence_key "
                    "WHERE m.knowledge_base_id=%s AND m.snapshot_id=%s AND f.evidence_key=ANY(%s::text[]) AND ("
                    + predicate + ")",
                    [kb, scope.snapshots[kb], list(keyed), *params],
                )
                for key, question, variants, answer, conditions, source in cursor.fetchall():
                    found[key] = retrieval.FAQRecord(keyed[key], question, tuple(variants), answer, conditions, source)
        return [found.get(identity.key) for identity in identities]

    def query(self, query, *, active, **options):
        if active.active_snapshot_id is None:
            raise retrieval.SnapshotNotReady("knowledge base has no active snapshot")
        manifest = self.snapshot_manifest(active.active_snapshot_id, active.knowledge_base_id)
        service = retrieval.RetrievalService(self.store)
        methods = set(manifest.get("required_indexes", ("vector", "bm25")))
        service.routes = tuple(service._backend_route(active.knowledge_base_id, method)
                               for method in ("vector", "bm25", "faq_vector", "faq_bm25") if method in methods)
        return service.query(query, knowledge_base_ids=(active.knowledge_base_id,),
            authorization=retrieval.AuthorizationScope((active.knowledge_base_id,),
                document_ids={active.knowledge_base_id: tuple(active.published_versions)},
                faq_item_ids={active.knowledge_base_id: tuple(active.faq_versions)}),
            snapshot_ids={active.knowledge_base_id: active.active_snapshot_id}, **options)

    @contextmanager
    def kb_guard(self, kb):
        key = int.from_bytes(hashlib.sha256(f"knowledge-publication:{kb}".encode()).digest()[:8], "big", signed=True)
        with psycopg.connect(self.settings.database_url, autocommit=True, row_factory=dict_row) as guard:
            guard.execute("SELECT pg_advisory_lock(%s)", (key,))
            try:
                yield guard
            finally:
                guard.execute("SELECT pg_advisory_unlock(%s)", (key,))

    def snapshot_manifest(self, snapshot_id, kb="default"):
        if snapshot_id is None:
            return {"identities": []}
        with connect(self.settings) as db:
            return db.execute("SELECT manifest FROM retrieval.snapshots WHERE knowledge_base_id=%s AND snapshot_id=%s",
                              (kb, snapshot_id)).fetchone()["manifest"]

    def prepare_rebuild_checkpoint(self, task):
        with connect(self.settings) as db:
            row = db.execute(
                "SELECT b.active_snapshot_id, s.manifest FROM knowledge_bases b "
                "LEFT JOIN retrieval.snapshots s ON s.knowledge_base_id=b.id AND s.snapshot_id=b.active_snapshot_id "
                "WHERE b.id=%s",
                (task["kb_id"],),
            ).fetchone()
        active = row["active_snapshot_id"] if row else None
        if not active:
            return None
        manifest = row["manifest"] or {"identities": []}
        binding = manifest.get("index_options", {}).get("vector", {})
        active_encoder = binding.get("scheme", {}).get("document_role", {}).get("encoder_id")
        task_encoder = f"openai-compatible:{task['profile_fingerprint']}"
        if not active_encoder or active_encoder == task_encoder:
            return None
        checkpoint = dict(task.get("checkpoint", {}))
        if checkpoint.get("rebuild_base_snapshot_id"):
            return None
        checkpoint["rebuild_base_snapshot_id"] = active
        self._save_rebuild_checkpoint(task, checkpoint)
        return checkpoint

    def _save_rebuild_checkpoint(self, task, checkpoint):
        with connect(self.settings) as db:
            row = db.execute("UPDATE knowledge_import_tasks SET checkpoint=checkpoint||%s WHERE id=%s "
                             "AND lease_token=%s AND lease_owner=%s AND lease_expires_at>now() "
                             "AND cancel_requested=false RETURNING id",
                             (Jsonb(checkpoint), task["id"], task["lease_token"], task["lease_owner"])).fetchone()
        if row is None:
            raise RuntimeError("task_lease_lost")

    def records_for_rebuild(self, task, records, scheme, *, persist_requests=True):
        """Return the frozen complete record set required by a scheme migration."""
        checkpoint = task.get("checkpoint", {})
        base = checkpoint.get("rebuild_base_snapshot_id")
        if base is None:
            with connect(self.settings) as db:
                row = db.execute(
                    "SELECT b.active_snapshot_id, s.manifest FROM knowledge_bases b "
                    "LEFT JOIN retrieval.snapshots s ON s.knowledge_base_id=b.id AND s.snapshot_id=b.active_snapshot_id "
                    "WHERE b.id=%s",
                    (task["kb_id"],),
                ).fetchone()
            base = row["active_snapshot_id"] if row else None
            previous = (row["manifest"] if row and row["manifest"] else None) or {"identities": []}
        else:
            previous = self.snapshot_manifest(base, task["kb_id"])
        binding = previous.get("index_options", {}).get("vector")
        changed = bool(binding and scheme_from_metadata(binding["scheme"]).identity != scheme.identity)
        if not changed and not checkpoint.get("rebuild_base_snapshot_id"):
            return tuple(records), False
        if not checkpoint.get("rebuild_base_snapshot_id"):
            checkpoint = {**checkpoint, "rebuild_base_snapshot_id": base}
            self._save_rebuild_checkpoint(task, checkpoint)
        selected_keys = binding.get("identities", []) if binding else []
        identities = [parsed for key in selected_keys
                      if (parsed := retrieval.EvidenceIdentity.from_key(key)).document_id != task["document_id"]]
        document_ids = {identity.document_id for identity in identities}
        if identities:
            scope = self.store.pin((task["kb_id"],), authorization=retrieval.AuthorizationScope(
                (task["kb_id"],), document_ids={task["kb_id"]: tuple(document_ids)},
                faq_item_ids={task["kb_id"]: ()}), snapshot_ids={task["kb_id"]: base})
            existing = self.read_many(identities, scope=scope)
        else:
            existing = []
        selected = tuple(record for record in existing if record is not None) + tuple(records)
        request_keys = [identity.key for identity in self._encoding_identities(selected, scheme)]
        if persist_requests and checkpoint.get("rebuild_request_identities") != request_keys:
            checkpoint = {**checkpoint, "rebuild_request_identities": request_keys}
            self._save_rebuild_checkpoint(task, checkpoint)
        return selected, True

    def request_records(self, records, adapter):
        """Rebuild the exact request set recorded before provider sends."""
        if not adapter.task_id:
            return tuple(records)
        with connect(self.settings) as db:
            task = db.execute("SELECT t.*,v.chunk_manifest FROM knowledge_import_tasks t JOIN knowledge_document_versions v "
                              "ON v.document_id=t.document_id AND v.version=t.document_version WHERE t.id=%s",
                              (adapter.task_id,)).fetchone()
        if not task or not task.get("checkpoint", {}).get("rebuild_base_snapshot_id"):
            return tuple(records)
        original = tuple(records)
        # The current task's manifest is authoritative; the frozen base snapshot supplies prior documents.
        documents = self.records_for_rebuild(task, original, IndexSchemeVersion(adapter.metadata),
                                             persist_requests=False)[0]
        return (*documents, *self._faq_rebuild_records(adapter, task=task))

    def _faq_rebuild_records(self, adapter, *, task=None):
        with connect(self.settings) as db:
            if task is None and adapter.task_id:
                task = db.execute('SELECT kb_id,checkpoint FROM knowledge_import_tasks WHERE id=%s',
                                  (adapter.task_id,)).fetchone()
            kb = task['kb_id'] if task else 'default'
            base = (task.get('checkpoint') or {}).get('rebuild_base_snapshot_id') if task else None
            if not base:
                base = db.execute('SELECT active_snapshot_id FROM knowledge_bases WHERE id=%s', (kb,)).fetchone()['active_snapshot_id']
        binding = self.snapshot_manifest(base,kb).get('index_options',{})
        keys, scheme = binding.get('faq',{}).get('identities',[]), binding.get('faq_vector',{}).get('scheme')
        if not keys or not scheme or scheme_from_metadata(scheme).identity == IndexSchemeVersion(adapter.metadata).identity:
            return ()
        identities = tuple(retrieval.FAQIdentity.from_key(key) for key in keys)
        scope = self.store.pin((kb,),authorization=retrieval.AuthorizationScope((kb,),
            document_ids={kb:()},faq_item_ids={kb:tuple(i.item_id for i in identities)}),snapshot_ids={kb:base})
        return tuple(record for record in self.read_many(identities, scope=scope) if record is not None)

    def index_document(self, records, adapter, *, remaining=None, retry_retryable=False):
        result = self.store.index_documents(records, adapter, max_batch_size=4, max_tokens=512,
                                          max_retries=0, token_counter=adapter.token_counter,
                                          remaining=remaining, retry_retryable=retry_retryable)
        if any(item.status != 'stored' for item in result.items):
            return result
        faqs = self._faq_rebuild_records(adapter)
        if faqs:
            rebuilt = self.store.index_faq(faqs, adapter, max_batch_size=4, max_tokens=512, max_retries=0,
                token_counter=adapter.token_counter, remaining=remaining, retry_retryable=retry_retryable)
            result = replace(result, items=(*result.items, *rebuilt.items))
        return result

    def _encoding_identities(self, records, scheme):
        """Reproduce module4's KB-qualified document namespace for durable requests."""
        identities = []
        for row in records:
            if isinstance(row.identity,retrieval.FAQIdentity):
                identity = row.identity
                namespace = canonical_json(['retrieval-faq',self.store.schema,identity.knowledge_base_id,identity.item_id])
                identities.extend(LogicalIndexIdentity(namespace,identity.version,
                    canonical_json([*identity.parts,'question',ordinal]),scheme.identity,identity.version)
                    for ordinal,_ in enumerate(row.questions))
                continue
            chunk = replace(row.to_chunk_record(), document_id=canonical_json(
                ["retrieval", self.store.schema, row.identity.knowledge_base_id, row.identity.document_id]))
            identities.append(LogicalIndexIdentity(chunk.document_id, chunk.document_version, chunk.chunk_id,
                                                   scheme.identity, chunk.chunk_version))
        return identities

    def _attempts_by_identity(self, identities):
        identities = tuple(identities)
        if not identities:
            return {}
        repository = self.store.request_repository
        if not hasattr(repository, "_transaction"):
            result = {}
            for identity in identities:
                attempt = repository.get_attempt_for_identity(identity)
                if attempt is not None:
                    result[identity.key] = (attempt.attempt_id, attempt.request_id, attempt.status)
            return result
        with repository._transaction() as cursor:
            cursor.execute(
                "SELECT document_id,document_version,chunk_id,chunk_version,scheme_identity,"
                "attempt_id,request_id,status FROM embedding_request_attempts "
                "WHERE (document_id,document_version,chunk_id,chunk_version,scheme_identity) IN ("
                "SELECT * FROM unnest(%s::text[],%s::text[],%s::text[],%s::text[],%s::text[]))",
                (
                    [i.document_id for i in identities],
                    [i.document_version for i in identities],
                    [i.chunk_id for i in identities],
                    [i.chunk_version for i in identities],
                    [i.scheme_identity for i in identities],
                ),
            )
            rows = cursor.fetchall()
        by_tuple = {(r[0], r[1], r[2], r[3], r[4]): (r[5], r[6], r[7]) for r in rows}
        return {
            i.key: by_tuple[key_tuple]
            for i in identities
            if (key_tuple := (i.document_id, i.document_version, i.chunk_id, i.chunk_version, i.scheme_identity)) in by_tuple
        }

    def request_states(self, records, adapter):
        """The durable attempts of the complete (possibly rebuilt) batch with state.

        The identity is rebuilt from the frozen scheme, so a changed configuration
        cannot silently re-target a request that was persisted under another one.
        """
        scheme = IndexSchemeVersion(adapter.metadata)
        identities = self._encoding_identities(self.request_records(records, adapter), scheme)
        attempts = self._attempts_by_identity(identities)
        return [
            {
                "attempt_id": None if (attempt := attempts.get(identity.key)) is None else attempt[0],
                "request_id": None if attempt is None else attempt[1],
                "identity": identity.key,
                "status": "absent" if attempt is None else attempt[2],
            }
            for identity in identities
        ]

    def adjudicate_requests(self, records, adapter, *, state, actor, reason, attempt_ids=None):
        """Human adjudication of uncertain requests; succeeded is never accepted here.

        The local provider has no status query, so only the operator's evidence can
        move a persisted request to failed or retryable. An already decided request is
        left untouched, which is what makes a crash between two of them recoverable.
        """
        scheme = IndexSchemeVersion(adapter.metadata)
        repository = self.store.request_repository
        identities = self._encoding_identities(self.request_records(records, adapter), scheme)
        attempts = self._attempts_by_identity(identities)
        decided = []
        for identity in identities:
            attempt = attempts.get(identity.key)
            if attempt is None or (attempt_ids is not None and attempt[0] not in attempt_ids):
                continue
            indexing.adjudicate_index_request(identity, repository, state=state, actor=actor, reason=reason)
            decided.append({"attempt_id": attempt[0], "request_id": attempt[1],
                            "identity": identity.key, "state": state})
        return decided

    @contextmanager
    def prepare_faq_snapshot(self, kb, snapshot, faq_id, record, adapter, scheme):
        """Hold KB guard through the caller's organization transaction and pointer switch."""
        with self.kb_guard(kb) as guard:
            self._reconcile_locked(guard, kb)
            active = guard.execute('SELECT active_snapshot_id FROM knowledge_bases WHERE id=%s', (kb,)).fetchone()['active_snapshot_id']
            previous = self.snapshot_manifest(active, kb)
            options = previous.get('index_options', {})
            old_faqs = [parsed for k in options.get('faq', {}).get('identities', [])
                        if (parsed := retrieval.FAQIdentity.from_key(k)).item_id != faq_id]
            previous_scheme = options.get('faq_vector', {}).get('scheme')
            if old_faqs and previous_scheme and scheme_from_metadata(previous_scheme).identity != scheme.identity:
                scope = self.store.pin((kb,), authorization=retrieval.AuthorizationScope(
                    (kb,), document_ids={kb: ()}, faq_item_ids={kb: tuple(i.item_id for i in old_faqs)}),
                    snapshot_ids={kb: active})
                prior = tuple(record for record in self.read_many(old_faqs, scope=scope) if record is not None)
                rebuilt = self.store.index_faq(prior, adapter, max_batch_size=4, max_tokens=512,
                                               max_retries=0, token_counter=adapter.token_counter)
                if any(item.status != 'stored' for item in rebuilt.items):
                    raise FAQIndexPreparationFailed()
            doc_ids = [retrieval.EvidenceIdentity.from_key(k) for k in previous['identities']]
            doc_scheme = scheme_from_metadata(options['vector']['scheme']) if options.get('vector') else scheme
            self.store.prepare(kb, snapshot, doc_ids, faq_identities=(*old_faqs, record.identity),
                               required_indexes=('content', 'vector', 'bm25', 'faq', 'faq_vector', 'faq_bm25'),
                               field_types=previous.get('field_types', {'category': 'string'}), vector_scheme=doc_scheme,
                               vector_config=PhysicalIndexConfig(algorithm='exact'), faq_vector_scheme=scheme)
            yield

    def publish_operation(self, task, records, scheme):
        kb = task["kb_id"]
        with self.kb_guard(kb) as guard:
            self._reconcile_locked(guard, kb)
            operation = guard.execute("SELECT * FROM knowledge_publish_operations WHERE task_id=%s", (task["id"],)).fetchone()
            if operation and operation["state"] == "finalized":
                return
            if operation is None or operation["state"] == "planned":
                operation = self._commit_publishing_intent(guard, task, records, scheme, operation)
            self._finish_operation(guard, operation)

    def _commit_publishing_intent(self, guard, task, records, scheme, existing):
        """Durable publishing intent, serialized against cancel under one task row lock."""
        with guard.transaction():
            current = guard.execute("""SELECT *,(lease_token=%s AND lease_owner=%s AND lease_expires_at>now()
                AND cancel_requested=false AND status IN ('queued','parsing','embedding','indexing')) AS holds
                FROM knowledge_import_tasks WHERE id=%s FOR UPDATE""",
                (task["lease_token"], task["lease_owner"], task["id"])).fetchone()
            if not current["holds"]:
                raise RuntimeError("task_lease_lost")
            if existing is None:
                active = guard.execute("SELECT active_snapshot_id FROM knowledge_bases WHERE id=%s", (task["kb_id"],)).fetchone()["active_snapshot_id"]
                expected_base = (current.get("checkpoint") or {}).get("rebuild_base_snapshot_id")
                if expected_base and active != expected_base:
                    raise RuntimeError("publication_base_conflict")
                previous = self.snapshot_manifest(active, task["kb_id"])
                old_keys = [key for key in previous["identities"] if retrieval.EvidenceIdentity.from_key(key).document_id != task["document_id"]]
                new_keys = [record.identity.key for record in records]
                # T04 always selects all its flat chunks for both routes. Existing selections are preserved.
                binding = previous.get("index_options", {})
                vector_keys = [key for key in binding.get("vector", {}).get("identities", old_keys) if key in old_keys]
                bm25_keys = [key for key in binding.get("bm25", {}).get("evidence_keys", old_keys) if key in old_keys]
                all_keys = sorted(set(old_keys + new_keys))
                manifest = {"identities": all_keys, "vector_identities": sorted(set(vector_keys+new_keys)),
                            "bm25_identities": sorted(set(bm25_keys+new_keys)), "scheme": asdict(scheme.metadata),
                            "embedding_profile": current["embedding_profile"],
                            "field_types": previous.get("field_types", {"category": "string"}),
                             "faq_identities": previous.get("index_options", {}).get("faq", {}).get("identities", []),
                             "faq_scheme": asdict(scheme.metadata)}
                operation_id, snapshot_id = str(uuid4()), str(uuid4())
                guard.execute("""INSERT INTO knowledge_publish_operations(id,task_id,kb_id,document_id,document_version,base_snapshot_id,target_snapshot_id,manifest,state)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'planned')""", (operation_id, task["id"], task["kb_id"], task["document_id"],
                    task["document_version"], active, snapshot_id, Jsonb(manifest)))
                existing = guard.execute("SELECT * FROM knowledge_publish_operations WHERE id=%s", (operation_id,)).fetchone()
            # Committing the intent in the same decision as the cancel check means a
            # cancel that lands first keeps the worker out of source publication.
            guard.execute("UPDATE knowledge_publish_operations SET state='publishing' WHERE id=%s AND state<>'finalized'",
                          (existing["id"],))
            return guard.execute("SELECT * FROM knowledge_publish_operations WHERE id=%s", (existing["id"],)).fetchone()

    def _finish_operation(self, guard, operation):
        kb, target = operation["kb_id"], operation["target_snapshot_id"]
        published = guard.execute("SELECT published_at FROM retrieval.snapshots WHERE knowledge_base_id=%s AND snapshot_id=%s", (kb, target)).fetchone()
        if not published or published["published_at"] is None:
            manifest = operation["manifest"]
            faq_ids = [retrieval.FAQIdentity.from_key(k) for k in manifest.get("faq_identities", [])]
            faq_scheme = scheme_from_metadata(manifest["faq_scheme"]) if faq_ids else None
            self.store.prepare(kb, target, [retrieval.EvidenceIdentity.from_key(k) for k in manifest["identities"]],
                faq_identities=faq_ids, faq_vector_scheme=faq_scheme,
                required_indexes=("content", "vector", "bm25") + (("faq", "faq_vector", "faq_bm25") if faq_ids else ()), field_types=manifest["field_types"],
                vector_scheme=scheme_from_metadata(manifest["scheme"]), vector_config=PhysicalIndexConfig(algorithm="exact"),
                vector_identities=[retrieval.EvidenceIdentity.from_key(k) for k in manifest["vector_identities"]],
                bm25_identities=[retrieval.EvidenceIdentity.from_key(k) for k in manifest["bm25_identities"]])
            self.store.publish(kb, target)
        self.finalize_operation(guard, operation)

    def finalize_operation(self, guard, operation):
        """Single platform transaction, independently recoverable after source commit."""
        with guard.transaction():
            active = guard.execute("SELECT active_snapshot_id FROM knowledge_bases WHERE id=%s FOR UPDATE", (operation["kb_id"],)).fetchone()["active_snapshot_id"]
            if active not in (operation["base_snapshot_id"], operation["target_snapshot_id"]):
                raise RuntimeError("publication_base_conflict")
            guard.execute("UPDATE knowledge_documents SET published_version=%s,pending_version=NULL,revision=revision+1,updated_at=now() WHERE id=%s",
                          (operation["document_version"], operation["document_id"]))
            guard.execute("UPDATE knowledge_bases SET active_snapshot_id=%s,active_embedding_profile=%s,revision=revision+1 WHERE id=%s",
                          (operation["target_snapshot_id"], Jsonb(operation["manifest"]["embedding_profile"]), operation["kb_id"]))
            guard.execute("UPDATE knowledge_import_tasks SET status='ready',stage='ready',progress=100,error_code=NULL,lease_expires_at=NULL,updated_at=now() WHERE id=%s", (operation["task_id"],))
            guard.execute("UPDATE knowledge_publish_operations SET state='finalized',finalized_at=now() WHERE id=%s", (operation["id"],))

    def _reconcile_locked(self, guard, kb):
        """Only operations with committed publishing intent may be finished here.

        A merely planned operation still belongs to a live executor that has not
        passed the publish gate; resuming it here would race that worker's own
        intent decision and could publish a task its operator just cancelled.
        """
        operations = guard.execute("SELECT * FROM knowledge_publish_operations WHERE kb_id=%s AND state='publishing' ORDER BY created_at,id", (kb,)).fetchall()
        for operation in operations:
            self._finish_operation(guard, operation)

    def reconcile_kb(self, kb="default"):
        with self.kb_guard(kb) as guard:
            self._reconcile_locked(guard, kb)
