"""Persistent commands and safe knowledge projections; no source transactions here."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from ..model_settings import effective_configuration, load_stored, validate_endpoint
from ..models import ModelRuntime, embedding_profile_fingerprint
from .access import (can_read_current, current_actor, managed_document, manager_predicate, read_predicate,
                     require, require_governance)
from .index import PlatformEmbeddingAdapter, SourceIndex, TaskGuardBusy, task_guard
from .ingestion import records_from_manifest, retrieval
from ..token_counting import count_tokens

TERMINAL = ("ready", "cancelled")
WORK_STATES = ("queued", "parsing", "embedding", "indexing")


class ACL(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    global_: bool = Field(default=False, alias="global")
    department_ids: list[str] = Field(default_factory=list, max_length=200)
    role_ids: list[str] = Field(default_factory=list, max_length=200)
    user_ids: list[str] = Field(default_factory=list, max_length=200)


class ACLChange(ACL):
    revision: int = Field(gt=0)


class ManagerChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(gt=0)
    manager_ids: list[str] = Field(max_length=200)


class CreateDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    category: str = Field(default="", max_length=100)
    content: str = Field(min_length=1)
    acl: ACL = Field(default_factory=ACL)


class ReviseDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(gt=0)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=100)
    content: str = Field(min_length=1)


class ReindexProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str = Field(min_length=1, max_length=2000)
    model: str = Field(min_length=1, max_length=200)
    dimension: int = Field(gt=0, le=65536)


class ReviseChunk(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(gt=0)
    chunk_version: str = Field(min_length=1)
    text: str = Field(min_length=1)


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(gt=0)
    enabled: bool


class CancelTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_status: Literal["queued", "parsing", "embedding", "indexing", "failed"] | None = None
    reason: str = Field(default="", max_length=500)


class RetryTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_status: Literal["failed"] = "failed"


class AdjudicateTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["failed", "retryable"]
    reason: str = Field(min_length=1, max_length=500)


def backoff_seconds(settings, attempt):
    """Bounded backoff before the next execution; the last configured value repeats."""
    schedule = settings.knowledge_retry_backoff_seconds
    return schedule[min(max(attempt - 1, 0), len(schedule) - 1)]


def load_task(db, task_id, *, include_content=True):
    extra = "u.content,v.body," if include_content else ""
    return db.execute(f"""SELECT t.*,{extra}u.original_filename,v.chunk_revision,v.category,v.chunk_manifest,v.scheme_metadata
        FROM knowledge_import_tasks t JOIN knowledge_uploads u ON u.id=t.upload_id
        JOIN knowledge_document_versions v ON v.document_id=t.document_id AND v.version=t.document_version
        WHERE t.id=%s""", (task_id,)).fetchone()


def acl_view(db, document_id, global_):
    result = {"global": global_}
    for kind in ("department", "role", "user"):
        result[f"{kind}_ids"] = [r["subject_id"] for r in db.execute(
            f"SELECT subject_id FROM knowledge_acl_{kind}s WHERE document_id=%s ORDER BY subject_id", (document_id,))]
    return result


def _acl_views(db, rows):
    views = {
        row["id"]: {"global": row["acl_global"], "department_ids": [], "role_ids": [], "user_ids": []}
        for row in rows
    }
    if not rows:
        return views
    doc_ids = [row["id"] for row in rows]
    for kind in ("department", "role", "user"):
        for item in db.execute(
            f"SELECT document_id,subject_id FROM knowledge_acl_{kind}s "
            "WHERE document_id=ANY(%s::text[]) ORDER BY document_id,subject_id",
            (doc_ids,),
        ):
            views[item["document_id"]][f"{kind}_ids"].append(item["subject_id"])
    return views


def write_acl(db, document_id, acl):
    db.execute("UPDATE knowledge_documents SET acl_global=%s WHERE id=%s", (acl.global_, document_id))
    normalized = {"global": acl.global_}
    for kind in ("department", "role", "user"):
        db.execute(f"DELETE FROM knowledge_acl_{kind}s WHERE document_id=%s", (document_id,))
        subjects = sorted(set(getattr(acl, f"{kind}_ids")))
        normalized[f"{kind}_ids"] = subjects
        if subjects:
            db.execute(
                f"INSERT INTO knowledge_acl_{kind}s(document_id,subject_id) SELECT %s,unnest(%s::text[])",
                (document_id, subjects),
            )
    return normalized


def _format_document(row, acl, *, manage=False, manager_ids=None):
    result = {k: row[k] for k in ("id", "format", "enabled", "published_version", "pending_version", "revision", "updated_at")}
    result.update(acl=acl, acl_revision=row["acl_revision"],
                  status=row["processing_status"], processing_status=row["processing_status"],
                  title=row["title"] if row["can_read"] else None, can_read=row["can_read"])
    if manage:
        result.update(created_by=row["created_by"], manager_ids=manager_ids or [])
    else:
        chunk_count = row["chunk_count"] if "chunk_count" in row else len(row.get("chunk_manifest") or [])
        result.update(category=row["category"], chunk_count=chunk_count)
    return result


def document_projection(db, row, *, manage=False):
    manager_ids = None
    if manage:
        manager_ids = [r["user_id"] for r in db.execute(
            "SELECT user_id FROM knowledge_document_managers WHERE document_id=%s ORDER BY user_id", (row["id"],))]
    return _format_document(row, acl_view(db, row["id"], row["acl_global"]), manage=manage, manager_ids=manager_ids)


def project_documents(db, rows, *, manage=False):
    if not rows:
        return []
    acls = _acl_views(db, rows)
    managers_by_doc: dict[str, list[str]] = {row["id"]: [] for row in rows}
    if manage:
        for item in db.execute(
            "SELECT document_id,user_id FROM knowledge_document_managers "
            "WHERE document_id=ANY(%s::text[]) ORDER BY document_id,user_id",
            ([row["id"] for row in rows],),
        ):
            managers_by_doc[item["document_id"]].append(item["user_id"])
    return [
        _format_document(row, acls[row["id"]], manage=manage, manager_ids=managers_by_doc[row["id"]])
        for row in rows
    ]


def document_rows(db, actor, *, document_id=None, manage=False, q="", page=1, page_size=20, include_body=True, with_total=True):
    read_sql, read_args = read_predicate(actor)
    predicate, args = manager_predicate(actor) if manage else (read_sql, read_args)
    where = f"{predicate} AND d.deleted_at IS NULL"
    args = list(args)
    if document_id:
        where += " AND d.id=%s"
        args.append(document_id)
    if q:
        # Names are searchable only under exactly the same read gate as projection.
        where += f" AND (d.id ILIKE %s OR ({read_sql} AND v.title ILIKE %s))"
        args += [f"%{q}%", *read_args, f"%{q}%"]
    join = "FROM knowledge_documents d LEFT JOIN knowledge_document_versions v ON v.document_id=d.id AND v.version=COALESCE(d.published_version,d.pending_version)"
    total = db.execute(f"SELECT count(*) AS n {join} WHERE {where}", args).fetchone()["n"] if with_total else 0
    if with_total and not total:
        return [], 0
    body_col = "v.body," if include_body else ""
    rows = db.execute(f"""SELECT d.*,v.title,v.category,{body_col}v.upload_id,
        COALESCE(jsonb_array_length(v.chunk_manifest),0) AS chunk_count,
        {read_sql} AS can_read, COALESCE(t.status,'queued') AS processing_status {join}
        LEFT JOIN LATERAL (SELECT status FROM knowledge_import_tasks WHERE document_id=d.id ORDER BY created_at DESC LIMIT 1) t ON true
        WHERE {where} ORDER BY d.updated_at DESC,d.id LIMIT %s OFFSET %s""",
        [*read_args, *args, page_size, (page-1)*page_size]).fetchall()
    return rows, total if with_total else len(rows)


ERROR_MESSAGES = {
    "embedding_unknown": "模型请求结果尚未确定，等待安全处理",
    "task_deadline_exceeded": "处理预算已用尽，任务已停止；请重新提交",
}


def task_projection(db, actor, row):
    if "can_read" in row:
        can_read = row["can_read"]
    else:
        predicate, args = read_predicate(actor)
        can_read = db.execute(f"SELECT {predicate} AS allowed FROM knowledge_documents d WHERE d.id=%s",
                              [*args, row["document_id"]]).fetchone()["allowed"]
    result = {k: row[k] for k in ("id", "document_id", "status", "stage", "progress", "attempt", "error_code",
                                  "created_at", "updated_at", "recovery_state", "next_run_at", "deadline_at")}
    result["filename"] = row["original_filename"] if row["submitted_by"] == actor.id or can_read else None
    result["error_message"] = ERROR_MESSAGES.get(row["error_code"], "导入未完成，请检查服务配置或联系管理员") if row["error_code"] else None
    return result


def task_rows(db, actor, *, task_id=None, page=1, page_size=20, with_total=True):
    read_sql, read_args = read_predicate(actor)
    manager, args = manager_predicate(actor)
    where = f"(t.submitted_by=%s OR {manager})"
    args = [actor.id, *args]
    if task_id:
        where += " AND t.id=%s"
        args.append(task_id)
    join = "FROM knowledge_import_tasks t JOIN knowledge_documents d ON d.id=t.document_id JOIN knowledge_uploads u ON u.id=t.upload_id"
    total = db.execute(f"SELECT count(*) AS n {join} WHERE {where}", args).fetchone()["n"] if with_total else 0
    if with_total and not total:
        return [], 0
    rows = db.execute(
        f"SELECT t.*,u.original_filename,{read_sql} AS can_read {join} "
        f"WHERE {where} ORDER BY t.created_at DESC,t.id LIMIT %s OFFSET %s",
        [*read_args, *args, page_size, (page-1)*page_size],
    ).fetchall()
    return rows, total if with_total else len(rows)


def _single_task_projection(db, actor, task_id):
    return task_projection(db, actor, task_rows(db, actor, task_id=task_id, page_size=1, with_total=False)[0][0])


def peek_task(db, task_id):
    """Unlocked read used for the pre-checks; the guarded section re-validates."""
    row = db.execute("SELECT * FROM knowledge_import_tasks WHERE id=%s", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "资源不存在")
    return row


def managed_task(db, actor, task_id, *, lock=True):
    """Task management scope: the actor must currently manage the task's document."""
    row = db.execute("SELECT * FROM knowledge_import_tasks WHERE id=%s", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "资源不存在")
    managed_document(db, actor, row["document_id"], lock=lock)
    return db.execute("SELECT * FROM knowledge_import_tasks WHERE id=%s FOR UPDATE", (task_id,)).fetchone()


def recorded_intent(db, task_id):
    """The durable adjudication intent of an attempt that crashed before finishing."""
    row = db.execute("""SELECT i.after_data FROM knowledge_audits i
        WHERE i.action='adjudicate_intent' AND i.after_data->>'task_id'=%s
          AND NOT EXISTS (SELECT 1 FROM knowledge_audits d WHERE d.action='adjudicate_done'
                          AND d.after_data->>'decision_id'=i.after_data->>'decision_id')
        ORDER BY i.created_at DESC,i.id DESC LIMIT 1""", (task_id,)).fetchone()
    return row["after_data"] if row else None


def decision_audit(db, actor, task, action, data, request_id):
    """Durable record of an adjudication decision; credentials never enter it."""
    db.execute("""INSERT INTO knowledge_audits(id,document_id,actor_id,actor_name,action,revision_before,revision_after,
        before_data,after_data,request_id) VALUES (%s,%s,%s,%s,%s,%s,%s,'{}'::jsonb,%s,%s)""",
        (str(uuid4()), task["document_id"], actor.id, actor.display_name, action, task["attempt"], task["attempt"],
         Jsonb(data), request_id))


def cancel(db, actor, task_id, body, request_id):
    actor = current_actor(db, actor)
    require(actor, "knowledge:import")
    task = managed_task(db, actor, task_id)
    if task["status"] == "cancelled":
        return _single_task_projection(db, actor, task_id)
    operation = db.execute("SELECT state FROM knowledge_publish_operations WHERE task_id=%s", (task_id,)).fetchone()
    if task["status"] == "ready" or (operation and operation["state"] in ("publishing", "finalized")):
        raise HTTPException(409, "任务已完成或正在完成发布，不能取消")
    if body.expected_status is not None and task["status"] != body.expected_status:
        raise HTTPException(409, "任务状态已变化，请刷新后重试")
    if task["recovery_state"] == "awaiting_adjudication" or recorded_intent(db, task_id) is not None:
        raise HTTPException(409, "模型请求结果尚未确定，需先完成人工裁决")
    if task["status"] == "failed":
        if task["lease_expires_at"] is not None and task["lease_expires_at"] > datetime.now(timezone.utc):
            raise HTTPException(409, "任务正在执行，请等待当前执行结束")
    elif task["status"] not in WORK_STATES:
        raise HTTPException(409, "任务当前状态不能取消")
    row = db.execute("""UPDATE knowledge_import_tasks SET status='cancelled',stage='cancelled',cancelled_at=now(),
        cancel_requested=true,lease_owner=NULL,lease_token=NULL,lease_expires_at=now(),next_run_at=NULL,updated_at=now()
        WHERE id=%s AND status=%s AND cancel_requested=false RETURNING id""", (task_id, task["status"])).fetchone()
    if row is None:
        raise HTTPException(409, "任务状态已变化，请刷新后重试")
    db.execute("UPDATE knowledge_documents SET pending_version=NULL,revision=revision+1,updated_at=now() "
               "WHERE id=%s AND pending_version=%s", (task["document_id"], task["document_version"]))
    decision_audit(db, actor, task, "cancel", {"reason": body.reason, "previous_status": task["status"]}, request_id)
    db.commit()
    return _single_task_projection(db, actor, task_id)


def retry(db, actor, settings, task_id, body, request_id):
    actor = current_actor(db, actor)
    require(actor, "knowledge:import")
    task = peek_task(db, task_id)
    managed_document(db, actor, task["document_id"], lock=False)
    if body.expected_status != task["status"]:
        raise HTTPException(409, "任务状态已变化，请刷新后重试")
    operation = db.execute("SELECT state FROM knowledge_publish_operations WHERE task_id=%s", (task_id,)).fetchone()
    if task["status"] in TERMINAL or (operation and operation["state"] in ("publishing", "finalized")):
        raise HTTPException(409, "任务已完成或正在完成发布，不能重试")
    if task["recovery_state"] == "awaiting_adjudication":
        raise HTTPException(409, "模型请求结果尚未确定，需先完成人工裁决")
    if task["recovery_state"] == "adjudicated_failed":
        raise HTTPException(409, "该失败已安全终结，不能重试")
    if task["lease_expires_at"] is not None and task["lease_expires_at"] > datetime.now(timezone.utc):
        raise HTTPException(409, "任务正在执行，请等待当前执行结束")
    if task["deadline_at"] <= datetime.now(timezone.utc):
        raise HTTPException(409, "处理预算已用尽，不能重试")
    if task["attempt"] >= settings.knowledge_max_attempts:
        raise HTTPException(409, "执行次数已用尽，不能重试")
    # The same task guard the executor holds: an expired lease alone never proves the
    # provider call stopped, so a retry cannot start beside a still-draining executor.
    try:
        with task_guard(settings, task_id):
            return _retry_locked(db, actor, settings, task_id, body, request_id)
    except TaskGuardBusy:
        raise HTTPException(409, "原执行者仍在运行，请等待其停止后再试") from None


def _retry_locked(db, actor, settings, task_id, body, request_id):
    task = managed_task(db, actor, task_id)
    if body.expected_status != task["status"]:
        raise HTTPException(409, "任务状态已变化，请刷新后重试")
    if task["deadline_at"] <= datetime.now(timezone.utc) or task["attempt"] >= settings.knowledge_max_attempts:
        raise HTTPException(409, "处理预算或执行次数已用尽，不能重试")
    # A retry may only repeat what is provably free: an unfinished local step, already
    # stored vectors, or a request an operator judged retryable. Anything else would
    # resend a request whose billing is unknown, so it must be adjudicated first.
    stored = load_task(db, task_id, include_content=False)
    recovery = "none"
    if stored["chunk_manifest"] is not None:
        adapter = PlatformEmbeddingAdapter(None, settings, task_id=task_id, profile=task["embedding_profile"])
        states = SourceIndex(settings).request_states(records_from_manifest(stored["chunk_manifest"]), adapter)
        # No reservation means this slice never reached the provider; source indexing
        # can send it once, while replaying successful slices and respecting all others.
        undecided = [state for state in states if state["status"] in ("pending", "unknown")]
        if undecided:
            raise HTTPException(409, "模型请求结果尚未确定，需先完成人工裁决")
        if any(state["status"] == "failed" for state in states):
            raise HTTPException(409, "原始请求已失败，需先完成人工裁决")
        recovery = "retryable" if any(state["status"] == "retryable" for state in states) else "none"
    # The next runnable time is persisted so repeated clicks cannot start parallel executions.
    row = db.execute("""UPDATE knowledge_import_tasks SET status='queued',stage='queued',progress=0,error_code=NULL,
        recovery_state=%s,lease_owner=NULL,lease_token=NULL,lease_expires_at=now(),
        next_run_at=now()+make_interval(secs=>%s),updated_at=now()
        WHERE id=%s AND status=%s AND cancel_requested=false RETURNING id""",
        (recovery, backoff_seconds(settings, task["attempt"]), task_id, task["status"])).fetchone()
    if row is None:
        raise HTTPException(409, "任务状态已变化，请刷新后重试")
    decision_audit(db, actor, task, "retry", {"previous_status": task["status"], "attempt": task["attempt"],
                                              "recovery_state": recovery}, request_id)
    db.commit()
    return _single_task_projection(db, actor, task_id)


def adjudicate(db, actor, settings, task_id, body, request_id):
    """Operator decision on an uncertain request; succeeded is never accepted here."""
    actor = current_actor(db, actor)
    require(actor, "knowledge:import")
    row = peek_task(db, task_id)
    managed_document(db, actor, row["document_id"], lock=False)
    if row["recovery_state"] != "awaiting_adjudication":
        raise HTTPException(409, "只有结果待确认的请求才能裁决")
    # Lease expiry alone never proves the provider call stopped; the same task guard
    # the executor holds is what proves no source call is still in flight for it.
    if row["lease_expires_at"] is not None and row["lease_expires_at"] > datetime.now(timezone.utc):
        raise HTTPException(409, "原执行者仍在运行，请等待其停止后再裁决")
    try:
        with task_guard(settings, task_id):
            return _adjudicate_locked(db, actor, settings, task_id, body, request_id)
    except TaskGuardBusy:
        raise HTTPException(409, "原执行者仍在运行，请等待其停止后再裁决") from None


def _adjudicate_locked(db, actor, settings, task_id, body, request_id):
    task = managed_task(db, actor, task_id)
    if task["recovery_state"] != "awaiting_adjudication":
        raise HTTPException(409, "裁决状态已变化，请刷新后重试")
    stored = load_task(db, task_id, include_content=False)
    if stored["chunk_manifest"] is None:
        raise HTTPException(409, "任务尚未产生模型请求，无法裁决")
    # The scheme is rebuilt from the profile frozen at accept, never the active one.
    adapter = PlatformEmbeddingAdapter(None, settings, task_id=task_id, profile=task["embedding_profile"])
    index = SourceIndex(settings)
    manifest_records = records_from_manifest(stored["chunk_manifest"])
    states = index.request_states(manifest_records, adapter)
    # Unsent slices have no request to adjudicate; successful ones remain immutable.
    resolved = [state for state in states if state["status"] in ("failed", "retryable")]
    pending = [state for state in states if state["status"] in ("pending", "unknown")]
    # A crash between two requests leaves the durable intent behind; the same decision
    # is then resumed on the requests that are still undecided instead of being refused.
    recorded = recorded_intent(db, task_id)
    requests = [{key: state[key] for key in ("attempt_id", "request_id", "identity")} for state in states]
    if recorded is not None and recorded["requests"] != requests:
        raise HTTPException(409, "原始请求已变化，请核对保存的请求证据")
    if recorded is not None and (recorded.get("state"), recorded.get("actor"), recorded.get("reason")) != \
            (body.state, actor.id, body.reason):
        raise HTTPException(409, "已记录不同的裁决结论，请按原结论对账")
    if recorded is None and (resolved or not pending):
        raise HTTPException(409, "原始请求已变化，请核对保存的请求证据")
    if any(state["status"] != body.state for state in resolved):
        raise HTTPException(409, "已记录不同的裁决结论，请按原结论对账")
    if recorded is None:
        recorded = {"decision_id": str(uuid4()), "task_id": task_id, "state": body.state,
                    "actor": actor.id, "reason": body.reason, "requests": requests}
        decision_audit(db, actor, task, "adjudicate_intent", recorded, request_id)
        # Commit the intent before touching source requests; reacquire current scope
        # and row locks afterwards so cancel cannot be overwritten after this commit.
        db.commit()
    actor = current_actor(db, actor)
    require(actor, "knowledge:import")
    task = managed_task(db, actor, task_id)
    decided = index.adjudicate_requests(manifest_records, adapter, state=body.state,
                                        actor=actor.id, reason=body.reason,
                                        attempt_ids={state["attempt_id"] for state in pending})
    checkpoint = {**(task["checkpoint"] or {}), "adjudication": {
        "state": body.state, "actor": actor.id, "reason": body.reason,
        "requests": [{"attempt_id": state["attempt_id"], "request_id": state["request_id"],
                      "identity": state["identity"], "state": body.state} for state in resolved] + decided}}
    if task["status"] == "cancelled":
        values = (Jsonb(checkpoint), "retryable" if body.state == "retryable" else "adjudicated_failed",
                  "cancelled", "cancelled", task["progress"], task["error_code"], None)
    elif body.state == "retryable":
        # A source decision cannot grant a fresh execution budget.
        expired = task['deadline_at'] <= datetime.now(timezone.utc)
        exhausted = task['attempt'] >= settings.knowledge_max_attempts
        if expired or exhausted:
            values = (Jsonb(checkpoint), 'none', 'failed', 'failed', task['progress'],
                      'task_deadline_exceeded' if expired else 'task_attempt_budget_exceeded', None)
        else:
            values = (Jsonb(checkpoint), "retryable", "embedding", "embedding", 35, None,
                      backoff_seconds(settings, task["attempt"]))
    else:
        values = (Jsonb(checkpoint), "adjudicated_failed", "failed", "failed", task["progress"],
                  task["error_code"], None)
    db.execute("""UPDATE knowledge_import_tasks SET checkpoint=%s,recovery_state=%s,status=%s,stage=%s,progress=%s,
        error_code=%s,lease_owner=NULL,lease_token=NULL,lease_expires_at=now(),
        next_run_at=now()+make_interval(secs=>%s),updated_at=now() WHERE id=%s""", (*values, task_id))
    decision_audit(db, actor, task, "adjudicate_done",
                   {"decision_id": recorded["decision_id"], "state": body.state, "reason": body.reason,
                    "requests": checkpoint["adjudication"]["requests"]},
                   request_id)
    db.commit()
    return _single_task_projection(db, actor, task_id)


def submit(db, actor, settings, *, raw, filename, title, category, acl, key, action):
    actor = current_actor(db, actor)
    require(actor, f"knowledge:{action}")
    if not key or len(key) > 200:
        raise HTTPException(422, "需要有效的 Idempotency-Key")
    if not raw or len(raw) > settings.knowledge_upload_bytes:
        raise HTTPException(413 if raw else 422, "文件为空或超过大小上限")
    if acl.global_ or acl.department_ids or acl.role_ids or acl.user_ids:
        require(actor, "knowledge:acl")
    filename = PurePosixPath(filename.replace("\\", "/")).name[:200]
    normalized_acl = acl.model_dump(by_alias=True)
    for kind in ("department_ids", "role_ids", "user_ids"):
        normalized_acl[kind] = sorted(set(normalized_acl[kind]))
    raw_sha256 = hashlib.sha256(raw).hexdigest()
    fingerprint = hashlib.sha256(json.dumps([raw_sha256, filename, title, category, normalized_acl],
                                           ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    # Same lock order as settings save: capture and pending profile insertion are indivisible.
    load_stored(db, lock=True)
    previous = db.execute("SELECT t.*,u.original_filename FROM knowledge_import_tasks t JOIN knowledge_uploads u ON u.id=t.upload_id "
                          "WHERE t.submitted_by=%s AND t.action=%s AND t.idempotency_key=%s", (actor.id, action, key)).fetchone()
    if previous:
        if previous["request_fingerprint"] != fingerprint:
            raise HTTPException(409, "幂等键已用于不同请求")
        return task_projection(db, actor, previous)
    profile = ModelRuntime(db, settings).profile()
    ids = [str(uuid4()) for _ in range(5)]
    document_id, version, upload_id, task_id, chunk_revision = ids
    db.execute("INSERT INTO knowledge_documents(id,kb_id,created_by,pending_version) VALUES (%s,'default',%s,%s)", (document_id, actor.id, version))
    db.execute("INSERT INTO knowledge_document_managers VALUES (%s,%s)", (document_id, actor.id))
    db.execute("INSERT INTO knowledge_uploads(id,document_id,uploaded_by,original_filename,size_bytes,sha256,content) VALUES (%s,%s,%s,%s,%s,%s,%s)",
               (upload_id, document_id, actor.id, filename, len(raw), raw_sha256, raw))
    profile_hash = embedding_profile_fingerprint(profile)
    db.execute("INSERT INTO knowledge_document_versions(document_id,version,upload_id,title,category,chunk_revision,embedding_profile,profile_fingerprint) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
               (document_id, version, upload_id, title, category, chunk_revision, Jsonb(profile), profile_hash))
    write_acl(db, document_id, acl)
    db.execute("""INSERT INTO knowledge_import_tasks(id,kb_id,document_id,document_version,upload_id,submitted_by,action,idempotency_key,request_fingerprint,
               deadline_at,embedding_profile,profile_fingerprint) VALUES (%s,'default',%s,%s,%s,%s,%s,%s,%s,now()+make_interval(secs=>%s),%s,%s)""",
               (task_id, document_id, version, upload_id, actor.id, action, key, fingerprint, settings.knowledge_task_seconds, Jsonb(profile), profile_hash))
    db.commit()
    return _single_task_projection(db, actor, task_id)


def audit(db, actor, document_id, action, revision, before, after, request_id):
    db.execute("INSERT INTO knowledge_audits(id,document_id,actor_id,actor_name,action,revision_before,revision_after,before_data,after_data,request_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
               (str(uuid4()), document_id, actor.id, actor.display_name, action, revision, revision+1, Jsonb(before), Jsonb(after), request_id))


def reindex_document(db, actor, settings, document_id, body, request_id, key):
    actor = current_actor(db, actor)
    require(actor, "knowledge:update")
    require(actor, "settings:update")
    document = managed_document(db, actor, document_id, lock=True)
    if not can_read_current(db, actor, document_id):
        raise HTTPException(403, "缺少读取权限")
    if not key or len(key) > 200:
        raise HTTPException(422, "需要有效的 Idempotency-Key")
    fingerprint = hashlib.sha256(json.dumps([document_id, body.model_dump()], sort_keys=True).encode()).hexdigest()
    previous = db.execute("SELECT t.*,u.original_filename FROM knowledge_import_tasks t JOIN knowledge_uploads u ON u.id=t.upload_id "
                          "WHERE t.submitted_by=%s AND t.action='reindex' AND t.idempotency_key=%s",
                          (actor.id, key)).fetchone()
    if previous:
        if previous["request_fingerprint"] != fingerprint or previous["document_id"] != document_id:
            raise HTTPException(409, "幂等键已用于不同请求")
        return task_projection(db, actor, previous)
    if document["pending_version"] is not None:
        raise HTTPException(409, "文档版本正在准备")
    current = db.execute("SELECT v.*,u.original_filename FROM knowledge_document_versions v "
                         "JOIN knowledge_uploads u ON u.id=v.upload_id "
                         "WHERE v.document_id=%s AND v.version=%s",
                         (document_id, document["published_version"])).fetchone()
    if current is None:
        raise HTTPException(409, "文档尚未发布")
    if db.execute("SELECT 1 FROM knowledge_publish_operations WHERE kb_id=%s AND state='publishing'",
                  (document["kb_id"],)).fetchone():
        raise HTTPException(409, "知识库正在发布其他版本")
    stored = load_stored(db, lock=True)
    profile = dict(effective_configuration(stored, settings, "embedding")[0])
    for field, target in (("base_url", body.base_url), ("model", body.model), ("dimension", body.dimension)):
        if getattr(settings, f"embedding_{field}") is not None and target != getattr(settings, f"embedding_{field}"):
            raise HTTPException(409, "Embedding 字段由环境配置锁定，不能在重建请求中修改")
        profile[field] = target
    validate_endpoint(profile, settings, "embedding")
    profile_hash = embedding_profile_fingerprint(profile)
    version, task_id = str(uuid4()), str(uuid4())
    manifest = [
        {**entry, "identity": retrieval.EvidenceIdentity(
            document["kb_id"], document_id, version,
            (parsed := retrieval.EvidenceIdentity.from_key(entry["identity"])).chunk_id,
            parsed.chunk_version).key}
        for entry in current["chunk_manifest"]
    ]
    db.execute("""INSERT INTO knowledge_document_versions(document_id,version,upload_id,title,category,chunk_revision,
        embedding_profile,profile_fingerprint,body,parse_report,source_catalog,id_map,chunk_manifest,scheme_metadata)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL)""",
        (document_id, version, current["upload_id"], current["title"], current["category"], current["chunk_revision"],
         Jsonb(profile), profile_hash, current["body"], Jsonb(current["parse_report"]), Jsonb(current["source_catalog"]),
         Jsonb({**current["id_map"], "document_version": version}), Jsonb(manifest)))
    db.execute("UPDATE knowledge_documents SET pending_version=%s,revision=revision+1,updated_at=now() WHERE id=%s",
               (version, document_id))
    db.execute("""INSERT INTO knowledge_import_tasks(id,kb_id,document_id,document_version,upload_id,submitted_by,action,
        idempotency_key,request_fingerprint,deadline_at,embedding_profile,profile_fingerprint)
        VALUES (%s,%s,%s,%s,%s,%s,'reindex',%s,%s,now()+make_interval(secs=>%s),%s,%s)""",
        (task_id, document["kb_id"], document_id, version, current["upload_id"], actor.id, key, fingerprint,
         settings.knowledge_task_seconds, Jsonb(profile), profile_hash))
    db.commit()
    return _single_task_projection(db, actor, task_id) | {
        "document_version": version, "pending_version": version}


def revise_document(db, actor, settings, document_id, body, request_id):
    """Prepare an immutable replacement version while the published version remains readable."""
    actor = current_actor(db, actor)
    require(actor, "knowledge:update")
    row = managed_document(db, actor, document_id, lock=True)
    if row["revision"] != body.revision:
        raise HTTPException(409, "文档已被更新，请重新加载")
    if not can_read_current(db, actor, document_id):
        raise HTTPException(403, "缺少读取权限")
    if row["pending_version"] is not None:
        raise HTTPException(409, "文档已有版本正在准备")
    current = db.execute("""SELECT v.*,u.original_filename FROM knowledge_document_versions v
        JOIN knowledge_uploads u ON u.id=v.upload_id
        WHERE v.document_id=%s AND v.version=%s""", (document_id, row["published_version"])).fetchone()
    if current is None:
        raise HTTPException(409, "文档尚未发布")
    raw = body.content.encode("utf-8")
    if len(raw) > settings.knowledge_upload_bytes:
        raise HTTPException(413, "文件为空或超过大小上限")
    version, upload_id, task_id, chunk_revision = (str(uuid4()) for _ in range(4))
    title = body.title if body.title is not None else current["title"]
    category = body.category if body.category is not None else current["category"]
    # Lock model_settings in the same order as reindex_document and revise_chunk.
    load_stored(db, lock=True)
    profile = ModelRuntime(db, settings).profile()
    profile_hash = embedding_profile_fingerprint(profile)
    raw_sha256 = hashlib.sha256(raw).hexdigest()
    fingerprint = hashlib.sha256(json.dumps([raw_sha256, title, category, body.revision],
                                             ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    db.execute("""INSERT INTO knowledge_uploads(id,document_id,uploaded_by,original_filename,size_bytes,sha256,content)
        VALUES (%s,%s,%s,%s,%s,%s,%s)""", (upload_id, document_id, actor.id, current["original_filename"], len(raw),
                                            raw_sha256, raw))
    db.execute("""INSERT INTO knowledge_document_versions(document_id,version,upload_id,title,category,chunk_revision,
        embedding_profile,profile_fingerprint) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
               (document_id, version, upload_id, title, category, chunk_revision, Jsonb(profile), profile_hash))
    db.execute("UPDATE knowledge_documents SET pending_version=%s,revision=revision+1,updated_at=now() WHERE id=%s",
               (version, document_id))
    db.execute("""INSERT INTO knowledge_import_tasks(id,kb_id,document_id,document_version,upload_id,submitted_by,action,
        idempotency_key,request_fingerprint,deadline_at,embedding_profile,profile_fingerprint)
        VALUES (%s,%s,%s,%s,%s,%s,'revise',%s,%s,now()+make_interval(secs=>%s),%s,%s)""",
               (task_id, row["kb_id"], document_id, version, upload_id, actor.id, request_id, fingerprint,
                settings.knowledge_task_seconds, Jsonb(profile), profile_hash))
    audit(db, actor, document_id, "content", body.revision,
          {"version": row["published_version"], "content_sha256": hashlib.sha256(current["body"].encode()).hexdigest()},
          {"version": version, "content_sha256": raw_sha256, "pending": True}, request_id)
    db.commit()
    return _single_task_projection(db, actor, task_id) | {
        "document_version": version, "pending_version": version
    }


def revise_chunk(db, actor, settings, document_id, chunk_id, body, request_id):
    """Copy the whole manifest into a new version and replace one derived chunk."""
    actor = current_actor(db, actor)
    require(actor, "knowledge:update")
    row = managed_document(db, actor, document_id, lock=True)
    if row["revision"] != body.revision:
        raise HTTPException(409, "文档已被更新，请重新加载")
    if not can_read_current(db, actor, document_id):
        raise HTTPException(403, "缺少读取权限")
    if row["pending_version"] is not None:
        raise HTTPException(409, "文档已有版本正在准备")
    current = db.execute("SELECT * FROM knowledge_document_versions WHERE document_id=%s AND version=%s",
                         (document_id, row["published_version"])).fetchone()
    records = records_from_manifest(current["chunk_manifest"])
    target = next((record for record in records if record.identity.chunk_id == chunk_id), None)
    if target is None:
        raise HTTPException(404, "资源不存在")
    if target.identity.chunk_version != body.chunk_version:
        raise HTTPException(409, "切片已被更新，请重新加载")
    if not body.text.strip() or count_tokens(settings, body.text) > 512:
        raise HTTPException(422, "切片不能为空且不能超过 512 tokens")
    version, task_id, chunk_revision = (str(uuid4()) for _ in range(3))
    manifest = []
    for record in records:
        identity = retrieval.EvidenceIdentity(row["kb_id"], document_id, version,
                                              record.identity.chunk_id, chunk_revision)
        source = dict(record.source)
        text = record.text
        if record == target:
            text = body.text
            source.update(edited=True, alignment="edited", body_span=None, catalog=[],
                          unit_ids=[], projected_context="", requires_review=True,
                          derived_from=dict(zip(("knowledge_base_id", "document_id", "document_version",
                                                 "chunk_id", "chunk_version"), record.identity.parts)))
        manifest.append({"identity": identity.key, "text": text, "source": source, "metadata": record.metadata})
    # Capture the generation under the same model-settings lock as other submissions.
    load_stored(db, lock=True)
    profile = ModelRuntime(db, settings).profile()
    profile_hash = embedding_profile_fingerprint(profile)
    fingerprint = hashlib.sha256(json.dumps([target.identity.key, body.text, body.revision],
                                            ensure_ascii=False).encode()).hexdigest()
    db.execute("""INSERT INTO knowledge_document_versions(document_id,version,upload_id,title,category,chunk_revision,
        embedding_profile,profile_fingerprint,body,parse_report,source_catalog,id_map,chunk_manifest)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (document_id, version, current["upload_id"], current["title"], current["category"], chunk_revision,
         Jsonb(profile), profile_hash, current["body"], Jsonb(current["parse_report"]),
         Jsonb(current["source_catalog"]), Jsonb({**current["id_map"], "document_version": version,
                                               "derived_from_version": row["published_version"]}), Jsonb(manifest)))
    db.execute("UPDATE knowledge_documents SET pending_version=%s,revision=revision+1,updated_at=now() WHERE id=%s",
               (version, document_id))
    db.execute("""INSERT INTO knowledge_import_tasks(id,kb_id,document_id,document_version,upload_id,submitted_by,action,
        idempotency_key,request_fingerprint,deadline_at,embedding_profile,profile_fingerprint)
        VALUES (%s,%s,%s,%s,%s,%s,'revise',%s,%s,now()+make_interval(secs=>%s),%s,%s)""",
        (task_id, row["kb_id"], document_id, version, current["upload_id"], actor.id, request_id, fingerprint,
         settings.knowledge_task_seconds, Jsonb(profile), profile_hash))
    audit(db, actor, document_id, "chunks", body.revision,
          {"version": row["published_version"], "chunk_id": chunk_id, "chunk_version": body.chunk_version},
          {"version": version, "chunk_id": chunk_id, "chunk_version": chunk_revision,
           "text_sha256": hashlib.sha256(body.text.encode()).hexdigest(), "pending": True}, request_id)
    db.commit()
    return _single_task_projection(db, actor, task_id) | {
        "document_version": version, "pending_version": version}


def change_status(db, actor, document_id, body, request_id):
    actor = current_actor(db, actor)
    require(actor, "knowledge:update")
    row = managed_document(db, actor, document_id, lock=True)
    if row["revision"] != body.revision:
        raise HTTPException(409, "文档已被更新，请重新加载")
    before = {"enabled": row["enabled"], "deleted_at": row["deleted_at"]}
    db.execute("UPDATE knowledge_documents SET enabled=%s,revision=revision+1,updated_at=now() WHERE id=%s",
               (body.enabled, document_id))
    audit(db, actor, document_id, "status", body.revision, before, {"enabled": body.enabled}, request_id)
    db.commit()
    return {"id": document_id, "revision": body.revision + 1, "enabled": body.enabled}


def delete_document(db, actor, document_id, revision, request_id):
    actor = current_actor(db, actor)
    require(actor, "knowledge:delete")
    row = managed_document(db, actor, document_id, lock=True)
    if row["revision"] != revision:
        raise HTTPException(409, "文档已被更新，请重新加载")
    db.execute("UPDATE knowledge_documents SET deleted_at=now(),enabled=false,revision=revision+1,updated_at=now() WHERE id=%s",
               (document_id,))
    audit(db, actor, document_id, "delete", revision, {"enabled": row["enabled"], "deleted_at": None},
          {"enabled": False, "deleted": True}, request_id)
    db.commit()
    return {"id": document_id, "revision": revision + 1, "deleted": True}


def replace_acl(db, actor, document_id, body, request_id):
    actor = current_actor(db, actor)
    require(actor, "knowledge:acl")
    row = managed_document(db, actor, document_id, lock=True)
    if row["revision"] != body.revision:
        raise HTTPException(409, "文档已被更新，请重新加载")
    before = acl_view(db, document_id, row["acl_global"])
    after = write_acl(db, document_id, body)
    db.execute("UPDATE knowledge_documents SET revision=revision+1,acl_revision=acl_revision+1,updated_at=now() WHERE id=%s", (document_id,))
    audit(db, actor, document_id, "acl", body.revision, before, after, request_id)
    db.commit()
    return {"revision": body.revision+1, "acl": after}


def replace_managers(db, actor, document_id, body, request_id):
    actor = current_actor(db, actor)
    require(actor, "knowledge:assign")
    row = managed_document(db, actor, document_id, lock=True)
    if row["revision"] != body.revision:
        raise HTTPException(409, "文档已被更新，请重新加载")
    before = [r["user_id"] for r in db.execute("SELECT user_id FROM knowledge_document_managers WHERE document_id=%s ORDER BY user_id", (document_id,))]
    after = sorted(set(body.manager_ids))
    db.execute("DELETE FROM knowledge_document_managers WHERE document_id=%s", (document_id,))
    if after:
        db.execute("INSERT INTO knowledge_document_managers(document_id,user_id) SELECT %s,unnest(%s::text[])", (document_id, after))
    db.execute("UPDATE knowledge_documents SET revision=revision+1,updated_at=now() WHERE id=%s", (document_id,))
    audit(db, actor, document_id, "managers", body.revision, {"manager_ids": before}, {"manager_ids": after}, request_id)
    db.commit()
    return {"revision": body.revision+1, "manager_ids": after}
