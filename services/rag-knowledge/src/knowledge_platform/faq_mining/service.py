"""Scope-first log selection and live candidate projections shared with publishing."""
import json
from uuid import uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from ..knowledge.access import read_predicate, require

EVALUATION_VERSION = 'faq-complete-link-cosine-v2'


def operation_scope(db, owner_id):
    row = db.execute('SELECT user_ids,department_ids,revision FROM audit_operation_scopes WHERE grantee_id=%s',
                     (owner_id,)).fetchone()
    return dict(row) if row else {'user_ids': [], 'department_ids': [], 'revision': 0}


def owned_config(db, actor, config_id, *, lock=False):
    row = db.execute('SELECT * FROM faq_mining_configs WHERE id=%s AND owner_id=%s' +
                     (' FOR UPDATE' if lock else ''), (config_id, actor.id)).fetchone()
    if not row:
        raise HTTPException(404, '挖掘配置不存在')
    return row


def validate_partition(db, actor, users, departments):
    scope = operation_scope(db, actor.id)
    # A user partition can name users in an explicitly granted direct department.
    allowed_users = set(scope['user_ids'])
    if users:
        allowed_users.update(row['id'] for row in db.execute(
            'SELECT id FROM users WHERE id=ANY(%s) AND department_id=ANY(%s::text[])',
            (users, scope['department_ids'])).fetchall())
    if not (users or departments) or set(users) - allowed_users or set(departments) - set(scope['department_ids']):
        raise HTTPException(403, '运营分区超出当前明确授予的范围')


def scoped_turns(db, actor_id, config, start, end, *, candidate_id=None, scope=None):
    scope = operation_scope(db, actor_id) if scope is None else scope
    members = ' JOIN faq_candidate_members m ON m.request_id=t.request_id' if candidate_id else ''
    where = ' AND m.candidate_id=%s' if candidate_id else ''
    args = [scope['user_ids'], scope['department_ids'], config['user_ids'], config['department_ids'], start, end]
    if candidate_id:
        args.append(candidate_id)
    return db.execute(
        'SELECT t.request_id,t.question,t.accepted_at,t.message_id FROM chat_turns t '
        f'JOIN users u ON u.id=t.owner_id{members} '
        'WHERE (t.owner_id=ANY(%s::text[]) OR u.department_id=ANY(%s::text[])) '
        'AND (t.owner_id=ANY(%s::text[]) OR u.department_id=ANY(%s::text[])) '
        "AND t.state='completed' AND t.accepted_at>=%s AND t.accepted_at<%s" + where +
        ' ORDER BY t.accepted_at,t.request_id', args).fetchall()


def enqueue(db, config, key, trigger, now):
    from datetime import timedelta
    existing = db.execute('SELECT * FROM faq_mining_jobs WHERE owner_id=%s AND idempotency_key=%s',
                          (config['owner_id'], key)).fetchone()
    if existing:
        if existing['config_id'] != config['id']:
            raise HTTPException(409, '幂等键已用于另一配置')
        return job_view(existing)
    row = db.execute('INSERT INTO faq_mining_jobs(id,config_id,owner_id,idempotency_key,trigger,config_snapshot,'
                     'window_start,window_end) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *',
                     (str(uuid4()), config['id'], config['owner_id'], key, trigger,
                      Jsonb({name: config[name] for name in ('id','revision','user_ids','department_ids','window_days',
                                                           'min_frequency','semantic_threshold')}),
                      now - timedelta(days=config['window_days']), now)).fetchone()
    return job_view(row)


def job_view(row):
    # Execution statistics describe the old authorization snapshot; do not expose them
    # after revocation. Candidate projections calculate current counts independently.
    return {key: row[key] for key in ('id','config_id','trigger','status','attempt','error_code','created_at','finished_at')}


def evidence_for_members(db, actor, members):
    if not members:
        return []
    predicate, args = read_predicate(actor)
    rows = db.execute('SELECT DISTINCT e.knowledge_base_id,e.document_id,e.document_version,e.chunk_id,e.chunk_version,'
                      "e.source,v.title,LEFT(COALESCE(v.body,''),1600) AS excerpt,e.prompt_span FROM chat_used_evidence e "
                      'JOIN knowledge_documents d ON d.id=e.document_id AND d.published_version=e.document_version '
                      'JOIN knowledge_document_versions v ON v.document_id=d.id AND v.version=d.published_version '
                      f"WHERE e.message_id=ANY(%s) AND e.kind='document' AND {predicate} "
                      'ORDER BY e.document_id,e.document_version,e.chunk_id',
                      [[item['message_id'] for item in members], *args]).fetchall()
    if not rows:
        return []
    doc_ids = list({row['document_id'] for row in rows})
    manifest_keys = {
        (item['document_id'], item['version']): set(item['chunk_keys'])
        for item in db.execute(
            "SELECT v.document_id,v.version,ARRAY(SELECT entry->>'identity' "
            "FROM jsonb_array_elements(COALESCE(v.chunk_manifest,'[]'::jsonb)) entry) AS chunk_keys "
            'FROM knowledge_document_versions v JOIN knowledge_documents d '
            'ON d.id=v.document_id AND d.published_version=v.version WHERE v.document_id=ANY(%s::text[])',
            (doc_ids,),
        ).fetchall()
    }
    visible = []
    for row in rows:
        key = json.dumps([row['knowledge_base_id'],row['document_id'],row['document_version'],
                          row['chunk_id'],row['chunk_version']], separators=(',', ':'))
        if key in manifest_keys.get((row['document_id'], row['document_version']), ()):
            # Reference material is quoted as material, never promoted to a generated answer.
            visible.append({k: row[k] for k in ('knowledge_base_id','document_id','document_version',
                                                'chunk_id','chunk_version','source','title','excerpt')})
    return visible


def _project_candidate(db, actor, row, config, *, scope=None):
    members = scoped_turns(db, actor.id, config, row['window_start'], row['window_end'],
                           candidate_id=row['id'], scope=scope)
    if not members:
        return None
    evidence = evidence_for_members(db, actor, members)
    membership = sorted(item['request_id'] for item in members)
    evidence_ids = sorted(json.dumps([e['document_id'],e['document_version'],e['chunk_id'],e['chunk_version']]) for e in evidence)
    review_stale = (row['review_scope'] != membership or row['review_evidence'] != evidence_ids) if row['reviewed_by'] else False
    visible_questions = {item['question'] for item in members}
    cohesion = min((score for left,right,score in row['evaluation']['pair_scores']
                    if left in visible_questions and right in visible_questions), default=1.0)
    # Automatic question/answer are always projected from current authorized members.
    # A previous manual review is hidden when its supporting operational scope shrinks.
    return {'id': row['id'], 'config_id': row['config_id'], 'revision': row['revision'], 'status': row['status'],
            'question': row['question'] if row['reviewed_by'] and not review_stale else members[0]['question'],
            'answer': row['answer'] if row['reviewed_by'] and not review_stale else None,
            'reference_answer': evidence[0]['excerpt'] if evidence else None,
            'evidence_status': 'reference_available' if evidence else 'needs_evidence',
            'evidence': evidence, 'frequency': len(members),
            'variants': list(dict.fromkeys(item['question'] for item in members)),
            'window_start': row['window_start'], 'window_end': row['window_end'],
            'evaluation': {key: row['evaluation'][key] for key in ('method','model','model_version','threshold')} |
                          {'cohesion': cohesion, 'current_semantic_threshold': config['semantic_threshold']},
            'eligible': len(members) >= config['min_frequency'] and cohesion >= config['semantic_threshold'],
            'review_stale': review_stale,
            'reviewed_by': row['reviewed_by'], 'reviewed_at': row['reviewed_at'],
            'member_request_ids': membership, 'evidence_ids': evidence_ids}


def list_candidates_for_review(db, actor):
    require(actor, 'faq:read')
    rows = db.execute('SELECT * FROM faq_candidates WHERE owner_id=%s ORDER BY updated_at DESC,id', (actor.id,)).fetchall()
    if not rows:
        return []
    scope = operation_scope(db, actor.id)
    configs = {
        cfg['id']: cfg
        for cfg in db.execute('SELECT * FROM faq_mining_configs WHERE owner_id=%s', (actor.id,)).fetchall()
    }
    views = []
    for row in rows:
        config = configs.get(row['config_id'])
        if config is None:
            continue
        view = _project_candidate(db, actor, row, config, scope=scope)
        if view is not None:
            views.append(view)
    return views


def candidate_for_review(db, actor, candidate_id, *, lock=False):
    """Return (raw candidate row, live safe projection), or 404 outside actor ownership/scope.

    Publishing must additionally require faq:publish and an expected revision, under
    organization_change/current_actor serialization. Never publish the raw draft if
    projection.review_stale or projection.eligible is false.
    """
    require(actor, 'faq:read')
    row = db.execute('SELECT * FROM faq_candidates WHERE id=%s AND owner_id=%s' +
                     (' FOR UPDATE' if lock else ''), (candidate_id, actor.id)).fetchone()
    if not row:
        raise HTTPException(404, '候选不存在')
    config = owned_config(db, actor, row['config_id'])
    view = _project_candidate(db, actor, row, config)
    if view is None:
        raise HTTPException(404, '候选不存在')
    return row, view
