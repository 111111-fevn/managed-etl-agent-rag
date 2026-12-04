"""FAQ read ACL and maintenance scope are independent of source documents."""
from fastapi import HTTPException
from ..knowledge.access import require


def read_predicate(actor, alias='f', *, lifecycle=True):
    state = f"{alias}.enabled AND {alias}.status='published' AND" if lifecycle else ''
    return f"""(%s AND {state} ({alias}.acl_global
      OR EXISTS(SELECT 1 FROM faq_acl_departments a WHERE a.faq_id={alias}.id AND a.subject_id=%s)
      OR EXISTS(SELECT 1 FROM faq_acl_roles a WHERE a.faq_id={alias}.id AND a.subject_id=ANY(%s::text[]))
      OR EXISTS(SELECT 1 FROM faq_acl_users a WHERE a.faq_id={alias}.id AND a.subject_id=%s)))""", [
        'faq:read' in actor.permissions, actor.department_id, actor.role_ids, actor.id]


def readable(db, actor, faq_id, *, version=None, lifecycle=True):
    predicate, args = read_predicate(actor, lifecycle=lifecycle)
    row = db.execute(f'SELECT f.* FROM faqs f WHERE f.id=%s AND {predicate}', [faq_id,*args]).fetchone()
    if row is None or (version is not None and row['published_version'] != version):
        raise HTTPException(404, '资源不存在')
    return row


def maintained(db, actor, faq_id, *, lock=False):
    row = readable(db, actor, faq_id, lifecycle=False)
    if not db.execute('SELECT 1 FROM faq_managers WHERE faq_id=%s AND user_id=%s', (faq_id,actor.id)).fetchone():
        if not row['candidate_id']:
            raise HTTPException(404, '资源不存在')
        from ..faq_mining.service import candidate_for_review
        candidate_for_review(db, actor, row['candidate_id'])
    if lock:
        row = db.execute('SELECT * FROM faqs WHERE id=%s FOR UPDATE', (faq_id,)).fetchone()
    return row
