"""Scope-controlled Q&A audit: operational-scope grants and safe audit reads.

The audit is an operation capability, never a content read pass. An auditor reads only
the turns whose owner falls inside an explicitly granted operational scope, and only the
evidence the auditor can *currently* read under the very same predicate as a normal
content read. Every other identity -- document id, title, source, snapshot, evaluation
span -- is pruned before the projection leaves the server. Scope limits the audited
domain in SQL before any pagination or aggregate, so an unaudited admin sees zero turns.

The chat ledger (chat_turns/chat_used_evidence/chat_terminal_events/chat_model_calls) is
already an atomic, idempotent record written by the chat service; this module only reads
it and never re-counts, re-runs retrieval or duplicates usage.
"""
from __future__ import annotations

from importlib import import_module
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth import CurrentUser
from .chat.identity import from_row
from .db import Db
from .knowledge.access import read_predicate, require
from .organization import organization_change

_retrieval_module = import_module("app.modules.4_retrievalAndFusion")
router = APIRouter(tags=["问答审计"])

SCOPE_CAPABILITY = "audit:assign"
READ_CAPABILITY = "audit:read"
NOT_COLLECTED = "not_collected"
OPS_PERMISSIONS = ("audit:read", "faq:read", "gap:read", "analytics:read")

SCOPE_COLUMNS = "grantee_id,user_ids,department_ids,revision,created_by,updated_by,created_at,updated_at"
TURN_SELECT = ("t.*,u.username AS owner_username,u.display_name AS owner_display_name,"
               "(te.payload->>'faq_direct_hit')::boolean AS faq_direct_hit")


class ScopeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_ids: list[str] = Field(default_factory=list)
    department_ids: list[str] = Field(default_factory=list)
    # 0 means "no scope yet"; the first assignment creates revision 1.
    revision: int = Field(ge=0)

    @field_validator("user_ids", "department_ids")
    @classmethod
    def dedupe(cls, value: list[str]) -> list[str]:
        return sorted(set(value))


def _scope_row(db, grantee_id: str):
    return db.execute(f"SELECT {SCOPE_COLUMNS} FROM audit_operation_scopes WHERE grantee_id=%s",
                      (grantee_id,)).fetchone()


def _scope_view(row) -> dict | None:
    if row is None:
        return None
    return {"grantee_id": row["grantee_id"], "user_ids": list(row["user_ids"]),
            "department_ids": list(row["department_ids"]), "revision": row["revision"]}


def _scope_audit(db, actor, grantee_id: str, action: str, before, after) -> None:
    db.execute(
        "INSERT INTO audit_scope_audits(id,actor_id,actor_name,grantee_id,action,before_data,after_data) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (str(uuid4()), actor.id, actor.display_name, grantee_id, action,
         Jsonb(before) if before is not None else None, Jsonb(after) if after is not None else None),
    )


def _load_scope(db, grantee_id: str) -> tuple[list[str], list[str]]:
    row = _scope_row(db, grantee_id)
    return (list(row["user_ids"]), list(row["department_ids"])) if row else ([], [])


def _scope_clause(user_ids: list[str], department_ids: list[str]):
    # Operational scope narrows the audited domain before pagination/aggregate. Both sets
    # empty matches nothing, so a user without an assigned scope audits zero turns.
    return ("(t.owner_id = ANY(%s::text[]) OR u.department_id = ANY(%s::text[]))",
            [list(user_ids), list(department_ids)])


def _require_eligible_grantee(db, grantee_id: str) -> None:
    row = db.execute(
        "SELECT 1 FROM users WHERE id=%s AND enabled AND EXISTS ("
        "SELECT 1 FROM user_roles ur JOIN roles r ON r.id=ur.role_id "
        "WHERE ur.user_id=users.id AND r.permissions && %s::text[])",
        (grantee_id, list(OPS_PERMISSIONS)),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "审计人员不存在")


@router.get("/audit/assignees")
def audit_assignees(db: Db, user: CurrentUser):
    require(user, SCOPE_CAPABILITY)
    rows = db.execute(
        "SELECT u.id,u.username,u.display_name FROM users u WHERE u.enabled AND EXISTS ("
        "SELECT 1 FROM user_roles ur JOIN roles r ON r.id=ur.role_id "
        "WHERE ur.user_id=u.id AND r.permissions && %s::text[]) ORDER BY u.username,u.id",
        (list(OPS_PERMISSIONS),),
    ).fetchall()
    return {"items": rows}


@router.get("/users/{grantee_id}/operation-scope")
def read_operation_scope(grantee_id: str, db: Db, user: CurrentUser):
    require(user, SCOPE_CAPABILITY)
    _require_eligible_grantee(db, grantee_id)
    view = _scope_view(_scope_row(db, grantee_id))
    return view or {"grantee_id": grantee_id, "user_ids": [], "department_ids": [], "revision": 0}


@router.put("/users/{grantee_id}/operation-scope")
def write_operation_scope(grantee_id: str, body: ScopeInput, db: Db, user: CurrentUser):
    with organization_change(db, user, SCOPE_CAPABILITY) as actor:
        _require_eligible_grantee(db, grantee_id)
        # A scope never names a removed user/department; reject dangling references.
        if body.user_ids:
            found = db.execute("SELECT count(*) AS n FROM users WHERE id=ANY(%s)", (body.user_ids,)).fetchone()["n"]
            if found != len(body.user_ids):
                raise HTTPException(409, "范围包含不存在的用户")
        if body.department_ids:
            found = db.execute("SELECT count(*) AS n FROM departments WHERE id=ANY(%s)",
                               (body.department_ids,)).fetchone()["n"]
            if found != len(body.department_ids):
                raise HTTPException(409, "范围包含不存在的部门")
        before = _scope_view(_scope_row(db, grantee_id))
        before_revision = before["revision"] if before else 0
        if before_revision != body.revision:
            raise HTTPException(409, "数据已更新，请刷新后重试")
        db.execute(
            "INSERT INTO audit_operation_scopes(grantee_id,user_ids,department_ids,revision,created_by,updated_by) "
            "VALUES (%s,%s,%s,1,%s,%s) "
            "ON CONFLICT (grantee_id) DO UPDATE SET user_ids=EXCLUDED.user_ids,department_ids=EXCLUDED.department_ids,"
            "revision=audit_operation_scopes.revision+1,updated_by=EXCLUDED.updated_by,updated_at=now()",
            (grantee_id, body.user_ids, body.department_ids, actor.id, actor.id))
        after = _scope_view(_scope_row(db, grantee_id))
        _scope_audit(db, actor, grantee_id, "update" if before else "create", before, after)
    return after


def _base_projection(row: dict) -> dict:
    retrieval = row.get("retrieval") or {}
    identity_snapshot = row.get("identity_snapshot") or {}
    return {
        "id": row["request_id"],
        "conversation_id": row["conversation_id"],
        "session_id": row.get("session_id"),
        "message_id": row["message_id"],
        "user_id": row["owner_id"],
        "owner_username": row.get("owner_username"),
        "owner_display_name": row.get("owner_display_name"),
        "created_at": row["accepted_at"],
        "question": row["question"],
        "authorization_revision": identity_snapshot.get("authz_revision"),
        "retrieval_status": retrieval.get("status"),
        "result_status": row["result_status"],
        "evidence_status": row["evidence_status"],
        "state": row["state"],
        # A stable failure code, never the raw detail, so an error cannot leak content.
        "failure_code": row["failure_code"],
        "usage": row.get("usage"),
        "latency": row.get("latency"),
        "faq_direct_hit": row.get("faq_direct_hit"),
        # The pre-authorization filter never collects the full unauthorized blocklist, so
        # blocked ids stay null/not_collected (null means "not collected", not "none").
        "blocked_collection_status": NOT_COLLECTED,
        "blocked_ids": None,
    }


def _route_projection(route: dict, readable_identities: set[str]) -> dict:
    # Hide the existence of candidates the auditor cannot currently read.
    visible_count = sum(candidate.get("identity") in readable_identities
                        for candidate in route.get("candidates") or [])
    status = route.get("status")
    if status == "success" and not visible_count:
        status = "empty"
    return {"route_id": route.get("route_id"), "method": route.get("method"), "status": status,
            "reason": route.get("reason"), "algorithm": route.get("algorithm"),
            "candidate_limit": route.get("candidate_limit"), "limitations": route.get("limitations"),
            "candidate_count": visible_count}


def _auditor_readable(db, auditor, entries):
    """Project independently authorized current versions, never source ancestry."""
    from .faq.access import read_predicate as faq_predicate

    faq_targets: dict[str, Any] = {}
    doc_targets: dict[str, Any] = {}
    for key, item in entries:
        if not key:
            continue
        if item["kind"] == "faq":
            if key not in faq_targets:
                faq_targets[key] = _retrieval_module.FAQIdentity.from_key(key)
        else:
            if key not in doc_targets:
                doc_targets[key] = _retrieval_module.EvidenceIdentity.from_key(key)
    readable: set[str] = set()
    titles: dict[str, str] = {}
    if faq_targets:
        faq_sql, faq_args = faq_predicate(auditor)
        faq_ids = list({ident.item_id for ident in faq_targets.values()})
        rows = db.execute(
            "SELECT f.id,f.published_version,v.question FROM faqs f "
            "JOIN faq_versions v ON v.faq_id=f.id AND v.version=f.published_version "
            f"WHERE f.id=ANY(%s::text[]) AND {faq_sql}",
            [faq_ids, *faq_args],
        ).fetchall()
        faq_titles = {(row["id"], row["published_version"]): row["question"] for row in rows}
        for key, ident in faq_targets.items():
            title = faq_titles.get((ident.item_id, ident.version))
            if title is not None:
                readable.add(key)
                titles[key] = title
    if doc_targets:
        predicate, args = read_predicate(auditor)
        doc_ids = list({ident.document_id for ident in doc_targets.values()})
        rows = db.execute(
            "SELECT d.id,d.published_version,v.title,"
            "ARRAY(SELECT entry->>'identity' FROM jsonb_array_elements(COALESCE(v.chunk_manifest,'[]'::jsonb)) AS entry) AS chunk_keys "
            "FROM knowledge_documents d "
            "JOIN knowledge_document_versions v ON v.document_id=d.id AND v.version=d.published_version "
            f"WHERE d.id=ANY(%s::text[]) AND {predicate}",
            [doc_ids, *args],
        ).fetchall()
        doc_map = {(row["id"], row["published_version"]): (row["title"], set(row["chunk_keys"])) for row in rows}
        for key, ident in doc_targets.items():
            match = doc_map.get((ident.document_id, ident.document_version))
            if match is not None and key in match[1]:
                readable.add(key)
                titles[key] = match[0]
    return readable, titles


def _evidence_projection(item: dict, title) -> dict:
    span = item["prompt_span"]
    return {"kind": item["kind"], "knowledge_base_id": item["knowledge_base_id"],
            "document_id": item["document_id"], "document_version": item["document_version"],
            "title": title, "chunk_id": item["chunk_id"], "chunk_version": item["chunk_version"],
            "snapshot_id": item["snapshot_id"], "scheme_identity": item["scheme_identity"],
            "source": dict(item["source"]) if item["source"] else None,
            "faq_id": item.get("faq_id"), "faq_version": item.get("faq_version"),
            "span": {"start": span["start"], "end": span["end"]} if span else None,
            "acl_revision": item["acl_revision"], "displayed": item["displayed"]}


def _candidate_projection(candidate: dict, title) -> dict:
    return {"identity": candidate.get("identity"), "kind": candidate.get("kind", "document"),
             "faq_id": candidate.get("faq_id"), "faq_version": candidate.get("faq_version"), "document_id": candidate.get("document_id"),
            "document_version": candidate.get("document_version"), "title": title,
            "chunk_id": candidate.get("chunk_id"), "chunk_version": candidate.get("chunk_version"),
            "snapshot_id": candidate.get("snapshot_id"), "scheme_identity": candidate.get("scheme_identity"),
            "fused_score": candidate.get("fused_score")}


def _detail_projection(db, row: dict, auditor) -> dict:
    projection = _base_projection(row)
    retrieval = row.get("retrieval") or {}
    evidence = db.execute(
        "SELECT kind,knowledge_base_id,document_id,document_version,chunk_id,chunk_version,faq_id,faq_version,"
        "snapshot_id,scheme_identity,source,prompt_span,acl_revision,displayed "
        "FROM chat_used_evidence WHERE message_id=%s", (row["message_id"],)).fetchall()
    candidates = retrieval.get("candidates") or []
    keyed_evidence=[(from_row(item).key,item) for item in evidence if item['kind'] in ('document','faq')]
    keyed_candidates=[(item.get('identity'),dict(item,kind=item.get('kind','document'))) for item in candidates
                      if item.get('kind','document') in ('document','faq')]
    readable,titles=_auditor_readable(db,auditor,keyed_evidence+keyed_candidates)
    # Only evidence/candidates the auditor can currently read appear; every other identity
    # is omitted entirely, so no id/title/snapshot/selected/span of unread content leaks.
    projection["allowed_evidence"] = [_evidence_projection(item, titles[key])
                                      for key, item in keyed_evidence if key in readable]
    projection["authorized_candidates"] = [_candidate_projection(item, titles.get(key))
                                           for key, item in keyed_candidates if key in readable]
    projection["routes"] = [_route_projection(route, readable) for route in retrieval.get("routes") or []]
    projection["snapshots"] = sorted(
        {item["snapshot_id"] for key, item in keyed_evidence if key in readable and item.get("snapshot_id")}
        | {item["snapshot_id"] for key, item in keyed_candidates if key in readable and item.get("snapshot_id")})
    return projection


@router.get("/audits")
def list_audits(db: Db, user: CurrentUser, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                q: str = "", result_status: str = "", user_id: str = "", department_id: str = ""):
    require(user, READ_CAPABILITY)
    scope_users, scope_departments = _load_scope(db, user.id)
    clause, clause_args = _scope_clause(scope_users, scope_departments)
    where_sql = f"WHERE {clause}"
    filters, filter_args = [], []
    if result_status:
        filters.append("t.result_status=%s")
        filter_args.append(result_status)
    if user_id:
        filters.append("t.owner_id=%s")
        filter_args.append(user_id)
    if department_id:
        filters.append("u.department_id=%s")
        filter_args.append(department_id)
    if q:
        filters.append("t.question ILIKE %s")
        filter_args.append(f"%{q}%")
    if filters:
        where_sql += " AND " + " AND ".join(filters)
    # Scope (and filters) bound the domain before the total is computed.
    total = db.execute(
        f"SELECT count(*) AS n FROM chat_turns t JOIN users u ON u.id=t.owner_id {where_sql}",
        (*clause_args, *filter_args),
    ).fetchone()["n"]
    if not total:
        return {"items": [], "total": 0}
    rows = db.execute(
        f"SELECT {TURN_SELECT} FROM chat_turns t JOIN users u ON u.id=t.owner_id "
        f"LEFT JOIN chat_terminal_events te ON te.request_id=t.request_id {where_sql} "
        "ORDER BY t.accepted_at DESC,t.request_id DESC LIMIT %s OFFSET %s",
        (*clause_args, *filter_args, page_size, (page - 1) * page_size),
    ).fetchall()
    return {"items": [_base_projection(row) for row in rows], "total": total}


@router.get("/audits/{audit_id}")
def read_audit(audit_id: str, db: Db, user: CurrentUser):
    require(user, READ_CAPABILITY)
    scope_users, scope_departments = _load_scope(db, user.id)
    clause, clause_args = _scope_clause(scope_users, scope_departments)
    row = db.execute(
        f"SELECT {TURN_SELECT} FROM chat_turns t JOIN users u ON u.id=t.owner_id "
        f"LEFT JOIN chat_terminal_events te ON te.request_id=t.request_id "
        f"WHERE {clause} AND t.request_id=%s", (*clause_args, audit_id)).fetchone()
    if row is None:
        raise HTTPException(404, "审计记录不存在或不在运营范围内")
    return _detail_projection(db, row, user)
