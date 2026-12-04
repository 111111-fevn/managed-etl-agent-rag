"""Durable TXT worker: guarded execution, lease fencing and bounded retry."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import logging
import threading
from uuid import uuid4

from psycopg.types.json import Jsonb

from app.models.deadline import Deadline, DeadlineExceeded, deadline_scope
from app.models.embedding import IndexSchemeVersion, scheme_from_metadata
from ..db import connect
from ..models import ModelRuntime, embedding_profile_fingerprint
from .index import SourceIndex, PlatformEmbeddingAdapter, TaskGuardBusy, task_guard
from .ingestion import parse_and_chunk, records_from_manifest
from .service import backoff_seconds, load_task, recorded_intent

log = logging.getLogger(__name__)

WORK_STATES = ("queued", "parsing", "embedding", "indexing")
RECOVERABLE = ("none", "retryable")
FAILURE_CODES = {"embedding_unknown", "embedding_failed", "task_cancelled", "task_lease_lost",
                 "chunk_budget_exceeded", "token_budget_exceeded", "task_deadline_exceeded",
                  "task_attempt_budget_exceeded"}
# Every worker write is conditional on the whole lease: owner, token, unexpired,
# not cancelled and still inside a work state. Zero updated rows means the
# execution right is gone and nothing of this worker may reach the task.
LEASE_FENCE = """id=%s AND lease_owner=%s AND lease_token=%s AND lease_expires_at>now()
    AND cancel_requested=false AND status IN ('queued','parsing','embedding','indexing')"""


class ImportWorker:
    def __init__(self, settings):
        self.settings = settings
        self.owner = str(uuid4())
        self.index = SourceIndex(settings)
        self.deadline = None

    def load_task(self, task_id, *, include_content=True):
        with connect(self.settings) as db:
            return load_task(db, task_id, include_content=include_content)

    def candidates(self, task_id=None):
        if task_id is not None:
            return [task_id]
        with connect(self.settings) as db:
            rows = db.execute("""SELECT id FROM knowledge_import_tasks WHERE
                ((status='queued' AND (next_run_at IS NULL OR next_run_at<=now()))
                 OR (status IN ('parsing','embedding','indexing') AND lease_expires_at<now()
                     AND (next_run_at IS NULL OR next_run_at<=now())))
                AND recovery_state IN ('none','retryable') AND cancel_requested=false
                AND deadline_at>now() AND attempt<%s ORDER BY created_at,id""",
                (self.settings.knowledge_max_attempts,)).fetchall()
        return [row["id"] for row in rows]

    def claim(self, task_id):
        """Platform claim: eligibility, bounded backoff, budget and attempt accounting.

        A freshly claimed queued task immediately becomes 'parsing' so its live lease,
        not its status, is what keeps a second worker out until that lease expires.
        """
        with connect(self.settings) as db:
            row = db.execute("""SELECT * FROM knowledge_import_tasks WHERE
                ((status='queued' AND (next_run_at IS NULL OR next_run_at<=now()))
                 OR (status IN ('parsing','embedding','indexing') AND lease_expires_at<now()
                     AND (next_run_at IS NULL OR next_run_at<=now())))
                AND id=%s AND recovery_state IN ('none','retryable') AND cancel_requested=false
                AND deadline_at>now() AND attempt<%s ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1""",
                (task_id, self.settings.knowledge_max_attempts)).fetchone()
            if not row:
                return None
            token = str(uuid4())
            return db.execute("""UPDATE knowledge_import_tasks SET attempt=attempt+1,lease_owner=%s,lease_token=%s,
                lease_expires_at=now()+make_interval(secs=>%s),heartbeat_at=now(),next_run_at=NULL,
                status=CASE WHEN status='queued' THEN 'parsing' ELSE status END,
                stage=CASE WHEN status='queued' THEN 'parsing' ELSE stage END,updated_at=now()
                WHERE id=%s RETURNING *""", (self.owner, token, self.settings.knowledge_lease_seconds, row["id"])).fetchone()

    def check_task(self, task):
        with connect(self.settings) as db:
            row = db.execute("""SELECT lease_token,cancel_requested,lease_expires_at>now() AS live
                FROM knowledge_import_tasks WHERE id=%s""", (task["id"],)).fetchone()
        if row["cancel_requested"]:
            raise RuntimeError("task_cancelled")
        # An expired token cannot be revived, not even by this worker's own heartbeat.
        if row["lease_token"] != task["lease_token"] or not row["live"]:
            raise RuntimeError("task_lease_lost")
        self.deadline.check()

    def fence(self, task, *, checkpoint=None, **columns):
        """One fenced write: the lease journal plus the named task columns."""
        assignments = ["heartbeat_at=now()", "lease_expires_at=now()+make_interval(secs=>%s)", "updated_at=now()"]
        params = [self.settings.knowledge_lease_seconds]
        if checkpoint is not None:
            assignments.insert(0, "checkpoint=checkpoint||%s")
            params.insert(0, Jsonb(checkpoint))
        for name, value in columns.items():
            assignments.append(f"{name}=%s")
            params.append(value)
        with connect(self.settings) as db:
            row = db.execute(f"UPDATE knowledge_import_tasks SET {','.join(assignments)} WHERE {LEASE_FENCE} RETURNING id",
                             [*params, task["id"], self.owner, task["lease_token"]]).fetchone()
        if row is None:
            raise RuntimeError("task_lease_lost")

    @contextmanager
    def heartbeat(self, task):
        stopped = threading.Event()
        def beat():
            while not stopped.wait(self.settings.knowledge_heartbeat_seconds):
                try:
                    # Own short connection and short transaction; never a task transaction
                    # spanning parsing, network or source SQL.
                    self.fence(task)
                except Exception:
                    self.deadline.cancel()
                    return
        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stopped.set()
            thread.join(timeout=2)

    def run_stage(self, task, stage, work):
        self.check_task(task)
        progress = {"parsing": 10, "embedding": 35, "indexing": 75}[stage]
        self.fence(task, status=stage, stage=stage, progress=progress)
        with self.heartbeat(task), deadline_scope(self.deadline):
            result = work()
        self.check_task(task)
        self.fence(task, checkpoint={stage: True})
        return result

    def run_once(self, *, task_id=None):
        # Already-permitted publications are settled before any new execution, so a
        # restart neither re-encodes nor re-publishes and never spends an attempt on it.
        self.reconcile_pending_publications()
        self.settle_unclaimable_tasks()
        for candidate in self.candidates(task_id):
            try:
                # Task guard first: a live executor is never taken over in parallel.
                with task_guard(self.settings, candidate):
                    if self.settled(candidate):
                        return True
                    task = self.claim(candidate)
                    if task is None:
                        continue
                    return self.execute(task)
            except TaskGuardBusy:
                continue
        return False

    def settle_unclaimable_tasks(self):
        """Close exhausted executions only after the executor has drained.

        Budget exhaustion says nothing about a pending provider request. The task
        guard precedes document/task row locks and source KB guards, just as for
        retry/adjudication. A busy executor is skipped without blocking polling.
        """
        with connect(self.settings) as db:
            candidates = db.execute("""SELECT id,document_id FROM knowledge_import_tasks
                WHERE status IN ('queued','parsing','embedding','indexing','failed')
                  AND cancel_requested=false AND recovery_state IN ('none','retryable')
                  AND (lease_expires_at IS NULL OR lease_expires_at<=now())
                  AND (deadline_at<=now() OR attempt>=%s)""",
                (self.settings.knowledge_max_attempts,)).fetchall()
        for candidate in candidates:
            try:
                with task_guard(self.settings, candidate['id']):
                    self._settle_exhausted(candidate)
            except TaskGuardBusy:
                continue

    def _settle_exhausted(self, candidate):
        with connect(self.settings) as db:
            db.execute('SELECT id FROM knowledge_documents WHERE id=%s FOR UPDATE', (candidate['document_id'],))
            task = db.execute("""SELECT *,deadline_at<=now() AS expired FROM knowledge_import_tasks
                WHERE id=%s AND status IN ('queued','parsing','embedding','indexing','failed')
                  AND cancel_requested=false AND recovery_state IN ('none','retryable')
                  AND (lease_expires_at IS NULL OR lease_expires_at<=now())
                  AND (deadline_at<=now() OR attempt>=%s) FOR UPDATE""",
                (candidate['id'], self.settings.knowledge_max_attempts)).fetchone()
            if not task or db.execute("SELECT 1 FROM knowledge_publish_operations WHERE task_id=%s AND state='publishing'",
                                      (task['id'],)).fetchone():
                return
            stored = load_task(db, task['id'], include_content=False)
            states = []
            if stored['chunk_manifest'] is not None:
                adapter = PlatformEmbeddingAdapter(None, self.settings, task_id=task['id'], profile=task['embedding_profile'])
                states = self.index.request_states(records_from_manifest(stored['chunk_manifest']), adapter)
            unresolved = recorded_intent(db, task['id']) is not None or any(
                state['status'] in ('pending', 'unknown') for state in states)
            recovery = 'awaiting_adjudication' if unresolved else 'none'
            code = 'embedding_unknown' if unresolved else (
                'task_deadline_exceeded' if task['expired'] else 'task_attempt_budget_exceeded')
            db.execute("""UPDATE knowledge_import_tasks SET status='failed',stage='failed',error_code=%s,
                recovery_state=%s,lease_owner=NULL,lease_token=NULL,lease_expires_at=now(),
                next_run_at=NULL,updated_at=now() WHERE id=%s""", (code, recovery, task['id']))

    def reconcile_pending_publications(self):
        with connect(self.settings) as db:
            bases = [row["kb_id"] for row in db.execute(
                "SELECT DISTINCT kb_id FROM knowledge_publish_operations WHERE state='publishing'")]
        for kb in bases:
            self.index.reconcile_kb(kb)

    def settled(self, task_id):
        """True when reconciliation already brought this task to its durable end."""
        with connect(self.settings) as db:
            row = db.execute("SELECT status FROM knowledge_import_tasks WHERE id=%s", (task_id,)).fetchone()
        return bool(row) and row["status"] == "ready"

    def execute(self, task):
        # deadline_at is fixed at accept; restart and retry never refresh it.
        seconds = (task["deadline_at"] - datetime.now(timezone.utc)).total_seconds()
        self.deadline = Deadline(max(0.001, seconds))
        try:
            self.index.reconcile_kb(task["kb_id"])
            task = self.load_task(task["id"], include_content=False)
            if task["status"] == "ready":
                return True
            if task["chunk_manifest"] is None:
                task = self.load_task(task["id"], include_content=True)
                parsed_manifest = None
                def parse():
                    nonlocal parsed_manifest
                    parsed = parse_and_chunk(task, self.settings)
                    with connect(self.settings) as db:
                        self.check_task(task)
                        db.execute("""UPDATE knowledge_document_versions SET body=%s,parse_report=%s,source_catalog=%s,id_map=%s,chunk_manifest=%s
                            WHERE document_id=%s AND version=%s""", (parsed["body"], Jsonb(parsed["parse_report"]), Jsonb(parsed["source_catalog"]),
                            Jsonb(parsed["id_map"]), Jsonb(parsed["chunk_manifest"]), task["document_id"], task["document_version"]))
                    parsed_manifest = parsed["chunk_manifest"]
                self.run_stage(task, "parsing", parse)
                task = {**self.load_task(task["id"], include_content=False), "chunk_manifest": parsed_manifest}
            records = records_from_manifest(task["chunk_manifest"])
            # Worker owns this connection; no request transaction spans provider HTTP.
            updated_checkpoint = self.index.prepare_rebuild_checkpoint(task)
            if updated_checkpoint is not None:
                task = {**task, "checkpoint": updated_checkpoint}
            with connect(self.settings) as runtime_db:
                runtime_db.autocommit = True
                runtime = ModelRuntime(runtime_db, self.settings,
                                       allow_embedding_reindex=bool(task["checkpoint"].get("rebuild_base_snapshot_id")),
                                       task_id=task["id"], embedding_profile=task["embedding_profile"])
                if embedding_profile_fingerprint(runtime.profile()) != task["profile_fingerprint"]:
                    raise RuntimeError("embedding_profile_changed")
                adapter = PlatformEmbeddingAdapter(runtime, self.settings, task_id=task["id"])
                scheme = IndexSchemeVersion(adapter.metadata)
                indexed_records, rebuilding = self.index.records_for_rebuild(task, records, scheme)
                with connect(self.settings) as db:
                    row = db.execute(f"""UPDATE knowledge_import_tasks SET scheme_identity=%s,heartbeat_at=now(),
                        lease_expires_at=now()+make_interval(secs=>%s),updated_at=now() WHERE {LEASE_FENCE} RETURNING id""",
                        (scheme.identity, self.settings.knowledge_lease_seconds, task["id"], self.owner, task["lease_token"])).fetchone()
                    if not row:
                        raise RuntimeError("task_lease_lost")
                    version = db.execute("SELECT scheme_metadata FROM knowledge_document_versions WHERE document_id=%s AND version=%s FOR UPDATE",
                                          (task["document_id"], task["document_version"])).fetchone()
                    if version["scheme_metadata"] is not None and scheme_from_metadata(version["scheme_metadata"]).identity != scheme.identity:
                        raise RuntimeError("embedding_scheme_changed")
                    if version["scheme_metadata"] is None:
                        db.execute("UPDATE knowledge_document_versions SET scheme_metadata=%s WHERE document_id=%s AND version=%s",
                                   (Jsonb(asdict(adapter.metadata)), task["document_id"], task["document_version"]))
                def embed():
                    self.fence(task, checkpoint={"embedding_request_started": True})
                    # Only an explicit retryable adjudication may resend a persisted request.
                    permitted = task["recovery_state"] == "retryable"
                    result = self.index.index_document(indexed_records, adapter, remaining=self.deadline, retry_retryable=permitted)
                    if any(item.status != "stored" for item in result.items):
                        uncertain = any(item.status in ("unknown", "pending") for item in result.items)
                        if not uncertain:
                            self.fence(task, checkpoint={"embedding_request_started": False})
                        raise RuntimeError("embedding_unknown" if uncertain else "embedding_failed")
                    self.fence(task, checkpoint={"embedding": True, "embedding_request_started": False},
                               recovery_state="none")
                self.run_stage(task, "embedding", embed)
                self.run_stage(task, "indexing", lambda: self.index.publish_operation(task, records, scheme))
        except Exception as exc:
            # Publication failures keep durable intent/indexing, for reconcile without a new provider request.
            with connect(self.settings) as db:
                operation = db.execute("SELECT state FROM knowledge_publish_operations WHERE task_id=%s", (task["id"],)).fetchone()
                if operation and operation["state"] == "finalized":
                    return True
                if isinstance(exc, DeadlineExceeded):
                    code = "task_deadline_exceeded"
                else:
                    code = str(exc) if str(exc) in FAILURE_CODES else "import_failed"
                # An uncertain request keeps its receipts and waits for adjudication;
                # it is never re-queued for an automatic, possibly billed, resend.
                recovery = "awaiting_adjudication" if code == "embedding_unknown" else "none"
                # A committed publishing intent is finished by reconciliation, so the
                # backoff must not delay it; ordinary failures wait a bounded interval.
                next_run = "NULL" if operation else f"now()+make_interval(secs=>{backoff_seconds(self.settings, task['attempt'])})"
                row = db.execute(f"""UPDATE knowledge_import_tasks SET status=%s,error_code=%s,recovery_state=%s,
                    lease_owner=NULL,lease_token=NULL,lease_expires_at=now(),next_run_at={next_run},updated_at=now()
                    WHERE {LEASE_FENCE} RETURNING id""",
                    ("indexing" if operation else "failed", code, recovery,
                     task["id"], self.owner, task["lease_token"])).fetchone()
            log.warning("Import stage failed; task=%s code=%s fenced=%s exception=%s",
                        task["id"], code, row is not None, type(exc).__name__)
        return True
