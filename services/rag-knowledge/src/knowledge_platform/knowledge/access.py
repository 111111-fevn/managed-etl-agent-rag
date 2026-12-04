"""One SQL read predicate for lists, bodies, tasks and retrieval ingress."""
from dataclasses import dataclass, field

from fastapi import HTTPException

from ..auth import Identity, load_identity

GOVERNANCE = {f"knowledge:{action}" for action in ("create", "import", "update", "delete", "acl", "assign")}


def require(actor: Identity, permission: str):
    if permission not in actor.permissions:
        raise HTTPException(403, "缺少操作能力")


def require_governance(actor):
    if not GOVERNANCE.intersection(actor.permissions):
        raise HTTPException(403, "缺少操作能力")


def read_predicate(actor, alias="d"):
    return f"""(%s AND {alias}.enabled AND {alias}.deleted_at IS NULL AND {alias}.published_version IS NOT NULL
        AND ({alias}.acl_global
          OR EXISTS(SELECT 1 FROM knowledge_acl_departments a WHERE a.document_id={alias}.id AND a.subject_id=%s)
          OR EXISTS(SELECT 1 FROM knowledge_acl_roles a WHERE a.document_id={alias}.id AND a.subject_id=ANY(%s::text[]))
          OR EXISTS(SELECT 1 FROM knowledge_acl_users a WHERE a.document_id={alias}.id AND a.subject_id=%s)))""", [
              "knowledge:read" in actor.permissions, actor.department_id, actor.role_ids, actor.id]


def manager_predicate(actor, alias="d"):
    return f"EXISTS(SELECT 1 FROM knowledge_document_managers m WHERE m.document_id={alias}.id AND m.user_id=%s)", [actor.id]


def managed_document(db, actor, document_id, *, lock=False):
    predicate, args = manager_predicate(actor)
    row = db.execute(f"SELECT d.* FROM knowledge_documents d WHERE d.id=%s AND {predicate}" +
                     (" FOR UPDATE OF d" if lock else ""), [document_id, *args]).fetchone()
    if row is None:
        raise HTTPException(404, "资源不存在")
    return row


def current_actor(db, actor):
    # Matches organization mutations: serialize with current organization changes.
    db.execute("SELECT pg_advisory_xact_lock(721391048)")
    fresh = load_identity(db, actor.id, actor.session_id, require_live_session=True)
    if fresh is None:
        raise HTTPException(401, "登录状态已失效")
    return fresh


def can_read_current(db, identity, document_id, expected_version=None):
    predicate, args = read_predicate(identity)
    return bool(db.execute(f"SELECT 1 FROM knowledge_documents d WHERE d.id=%s AND {predicate} "
                           "AND (%s::text IS NULL OR d.published_version=%s)",
                           [document_id, *args, expected_version, expected_version]).fetchone())


@dataclass(frozen=True)
class ActiveReadScope:
    knowledge_base_id: str
    active_snapshot_id: str | None
    published_versions: dict[str, str]
    faq_versions: dict[str, str] = field(default_factory=dict)


def capture_active(db, identity, kb_id="default"):
    from ..faq.access import read_predicate as faq_predicate

    predicate, args = read_predicate(identity)
    faq_sql, faq_args = faq_predicate(identity)
    row = db.execute(
        f"""SELECT k.active_snapshot_id,
        COALESCE((SELECT jsonb_object_agg(d.id,d.published_version)
                  FROM knowledge_documents d WHERE d.kb_id=k.id AND {predicate}),'{{}}'::jsonb) AS versions,
        COALESCE((SELECT jsonb_object_agg(f.id,f.published_version)
                  FROM faqs f WHERE f.kb_id=k.id AND {faq_sql}),'{{}}'::jsonb) AS faq_versions
        FROM knowledge_bases k WHERE k.id=%s""",
        [*args, *faq_args, kb_id],
    ).fetchone()
    if row is None:
        raise HTTPException(404, "资源不存在")
    return ActiveReadScope(kb_id, row["active_snapshot_id"], row["versions"], row["faq_versions"])


def authorized_document_ids(db, identity, kb_id="default"):
    return tuple(capture_active(db, identity, kb_id).published_versions)
