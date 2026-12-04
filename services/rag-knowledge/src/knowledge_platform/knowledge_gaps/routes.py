from __future__ import annotations

from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Query, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from ..auth import CurrentUser, load_identity
from ..chat.evidence import SufficiencyPolicy
from ..audit import _load_scope, _scope_clause
from ..db import Db
from ..knowledge.access import can_read_current, current_actor, require
from .service import (scoped_gap, scoped_task, gap_view, task_view, task_change,
                      verification_view, solution_view, readable_categories, readable_categories_map)

router = APIRouter(tags=['知识缺口'])


class TaskCreate(BaseModel):
    assignee_id: str


class TaskUpdate(BaseModel):
    revision: int = Field(ge=1)
    assignee_id: str
    status: Literal['open', 'in_progress', 'cancelled']
    document_id: str | None = None
    document_version: str | None = None
    note: str = Field(default='', max_length=4000)


def require_assignee(db, gap, user_id):
    identity = load_identity(db, user_id)
    if identity is None or not {'gap:read', 'gap:update'} <= set(identity.permissions):
        raise HTTPException(409, '负责人需具备缺口读取和更新能力')
    users, departments = _load_scope(db, user_id)
    if gap['owner_id'] not in users and gap['department_id'] not in departments:
        raise HTTPException(409, '负责人不在该缺口的运营范围内')


@router.get('/knowledge-gaps')
def list_gaps(db: Db, user: CurrentUser, page: int = Query(1, ge=1),
              page_size: int = Query(20, ge=1, le=100), q: str = '',
              status: str = '', user_id: str = '', department_id: str = ''):
    require(user, 'gap:read')
    clause, args = _scope_clause(*_load_scope(db, user.id))
    base_from = 'FROM knowledge_gaps t JOIN users u ON u.id=t.owner_id'
    where_sql = f'WHERE {clause}'
    for column, value in [('t.status', status), ('t.owner_id', user_id), ('u.department_id', department_id)]:
        if value:
            where_sql += f' AND {column}=%s'
            args.append(value)
    if q:
        where_sql += ' AND t.question ILIKE %s'
        args.append(f'%{q}%')
    total = db.execute(f'SELECT count(*) AS n {base_from} {where_sql}', args).fetchone()['n']
    if not total:
        return {'total': 0, 'items': []}
    rows = db.execute('SELECT t.*,u.display_name AS owner_name,u.department_id,'
                      'COALESCE(occ.frequency,0) AS frequency,'
                      'COALESCE(occ.recent_frequency,0) AS recent_frequency '
                      f'{base_from} '
                      'LEFT JOIN LATERAL ('
                      'SELECT count(*) AS frequency,'
                      "count(*) FILTER (WHERE o.created_at>=now()-interval '30 days') AS recent_frequency "
                      'FROM knowledge_gap_occurrences o WHERE o.gap_id=t.id'
                      f') occ ON true {where_sql} '
                      'ORDER BY recent_frequency DESC,t.updated_at DESC,t.id '
                      'LIMIT %s OFFSET %s', (*args, page_size, (page - 1) * page_size)).fetchall()
    categories_by_gap = readable_categories_map(db, user, [row['id'] for row in rows])
    return {'total': total, 'items': [gap_view(row) | {'frequency': row['frequency'],
                                                      'recent_frequency': row['recent_frequency'],
                                                      'categories': categories_by_gap.get(row['id'], [])}
                                     for row in rows]}


@router.get('/knowledge-gaps/{gap_id}')
def get_gap(gap_id: str, db: Db, user: CurrentUser):
    require(user, 'gap:read')
    gap = scoped_gap(db, user, gap_id)
    occurrences = db.execute('SELECT request_id,evaluation,created_at FROM knowledge_gap_occurrences '
                             'WHERE gap_id=%s ORDER BY created_at DESC,request_id DESC LIMIT 50', (gap_id,)).fetchall()
    from .service import evaluation_view
    return gap_view(gap) | {
        'categories': readable_categories(db, user, gap_id),
        'occurrences': [{'request_id': row['request_id'], 'created_at': row['created_at'],
                         'evaluation': evaluation_view(row['evaluation'])} for row in occurrences],
        'tasks': [task_view(db, user, task) for task in db.execute(
            'SELECT * FROM knowledge_gap_tasks WHERE gap_id=%s ORDER BY created_at DESC,id', (gap_id,)).fetchall()],
        'assignees': [dict(row) for row in db.execute(
            'SELECT u.id,u.display_name FROM users u JOIN audit_operation_scopes s ON s.grantee_id=u.id '
            'WHERE u.enabled AND (%s=ANY(s.user_ids) OR %s=ANY(s.department_ids)) '
            'AND EXISTS (SELECT 1 FROM user_roles ur JOIN roles r ON r.id=ur.role_id '
            "WHERE ur.user_id=u.id AND 'gap:read'=ANY(r.permissions)) "
            'AND EXISTS (SELECT 1 FROM user_roles ur JOIN roles r ON r.id=ur.role_id '
            "WHERE ur.user_id=u.id AND 'gap:update'=ANY(r.permissions)) ORDER BY u.display_name,u.id",
            (gap['owner_id'], gap['department_id'])).fetchall()],
    }


@router.post('/knowledge-gaps/{gap_id}/tasks')
def create_task(gap_id: str, body: TaskCreate, db: Db, user: CurrentUser):
    actor = current_actor(db, user)
    require(actor, 'gap:read')
    require(actor, 'gap:create')
    gap = scoped_gap(db, actor, gap_id, lock=True)
    existing = db.execute("SELECT * FROM knowledge_gap_tasks WHERE gap_id=%s AND status IN ('open','in_progress')",
                          (gap_id,)).fetchone()
    if existing:
        return task_view(db, actor, existing)
    if gap['status'] == 'resolved':
        raise HTTPException(409, '缺口已解决；再次资料不足后可创建新任务')
    require_assignee(db, gap, body.assignee_id)
    task = db.execute('INSERT INTO knowledge_gap_tasks(id,gap_id,assignee_id,created_by) VALUES (%s,%s,%s,%s) RETURNING *',
                      (str(uuid4()), gap_id, body.assignee_id, actor.id)).fetchone()
    task_change(db, task['id'], actor, 'created', {'status': task['status'], 'assignee_id': body.assignee_id})
    view = task_view(db, actor, task)
    db.commit()
    return view


@router.get('/knowledge-gap-tasks/{task_id}')
def get_task(task_id: str, db: Db, user: CurrentUser):
    require(user, 'gap:read')
    _, task = scoped_task(db, user, task_id)
    return task_view(db, user, task, history=True)


@router.put('/knowledge-gap-tasks/{task_id}')
def update_task(task_id: str, body: TaskUpdate, db: Db, user: CurrentUser):
    actor = current_actor(db, user)
    require(actor, 'gap:read')
    require(actor, 'gap:update')
    gap, task = scoped_task(db, actor, task_id, lock=True)
    if body.revision != task['revision'] or task['status'] in ('resolved', 'cancelled'):
        raise HTTPException(409, '任务已更新或已结束，请刷新')
    require_assignee(db, gap, body.assignee_id)
    if bool(body.document_id) != bool(body.document_version):
        raise HTTPException(422, '补文必须指定文档及版本')
    if body.document_id and solution_view(db, actor, body.document_id, body.document_version) is None:
        raise HTTPException(409, '补文版本需为当前可读的已发布版本')
    task = db.execute('UPDATE knowledge_gap_tasks SET assignee_id=%s,status=%s,document_id=%s,document_version=%s,'
                      'note=%s,revision=revision+1,updated_at=now() WHERE id=%s RETURNING *',
                      (body.assignee_id, body.status, body.document_id, body.document_version, body.note, task_id)).fetchone()
    if body.status == 'in_progress':
        db.execute("UPDATE knowledge_gaps SET status='in_progress',revision=revision+1,updated_at=now() WHERE id=%s", (gap['id'],))
    elif body.status == 'cancelled' and gap['status'] == 'in_progress':
        db.execute("UPDATE knowledge_gaps SET status='open',revision=revision+1,updated_at=now() WHERE id=%s", (gap['id'],))
    task_change(db, task_id, actor, 'updated', body.model_dump())
    view = task_view(db, actor, task, history=True)
    db.commit()
    return view


@router.post('/knowledge-gap-tasks/{task_id}/verify')
def verify_task(task_id: str, request: Request, db: Db, user: CurrentUser,
                idempotency_key: str = Header(min_length=1, max_length=200)):
    service = request.app.state.chat_service
    actor = current_actor(db, user)
    require(actor, 'gap:read')
    require(actor, 'gap:update')
    gap, task = scoped_task(db, actor, task_id, lock=True)
    prior = db.execute('SELECT * FROM knowledge_gap_verifications WHERE task_id=%s AND idempotency_key=%s',
                       (task_id, idempotency_key)).fetchone()
    if prior:
        return verification_view(db, actor, prior)
    if task['status'] not in ('open', 'in_progress') or not task['document_id']:
        raise HTTPException(409, '活动任务需先关联具体已发布补文版本')
    if solution_view(db, actor, task['document_id'], task['document_version']) is None:
        raise HTTPException(409, '补文版本当前不可读或尚未发布')
    owner = load_identity(db, gap['owner_id'])
    if owner is None or not can_read_current(db, owner, task['document_id'], expected_version=task['document_version']):
        raise HTTPException(409, '原提问人当前无法读取补文版本')
    # A process may stop during retrieval. A later retry records its interrupted run,
    # while a concurrent live retry never executes a duplicate embedding request.
    db.execute("UPDATE knowledge_gap_verifications SET status='technical_error',failure_code='interrupted',finished_at=now() "
               "WHERE task_id=%s AND status='running' AND created_at<now()-(%s*interval '1 second')",
               (task_id, service.settings.chat_retrieval_timeout + 30))
    if db.execute("SELECT 1 FROM knowledge_gap_verifications WHERE task_id=%s AND status='running'", (task_id,)).fetchone():
        raise HTTPException(409, '该任务正在复验')
    frozen_policy = gap['evaluation']['policy']
    if frozen_policy['version'] != SufficiencyPolicy().version:
        raise HTTPException(409, '原充分性规则版本暂不支持复验')
    policy = SufficiencyPolicy(**(frozen_policy | {'stop_terms': tuple(frozen_policy['stop_terms']),
                                                  'disclaimers': tuple(frozen_policy['disclaimers'])}))
    run = db.execute('INSERT INTO knowledge_gap_verifications(id,task_id,idempotency_key,actor_id,status,'
                     'task_revision,gap_revision,owner_revision,document_id,document_version,policy) '
                     "VALUES (%s,%s,%s,%s,'running',%s,%s,%s,%s,%s,%s) RETURNING *",
                     (str(uuid4()), task_id, idempotency_key, actor.id, task['revision'], gap['revision'],
                      owner.authz_revision, task['document_id'], task['document_version'],
                      Jsonb(policy.parameters()))).fetchone()
    db.commit()
    evaluation, audit, failure = None, None, None
    try:
        result, decision, audit = service.retrieve_evidence(owner, gap['question'], policy=policy)
        evaluation = {'evaluation_version': decision.evaluation_version, 'policy': policy.parameters(),
                      'sufficient': decision.sufficient, 'reasons': list(decision.reasons),
                      'observations': decision.observations}
        # A complete, sufficient result must actually use the exact linked solution.
        supports_solution = any(getattr(item.identity, 'document_id', None) == task['document_id']
                                and getattr(item.identity, 'document_version', None) == task['document_version']
                                and item.coverage >= policy.question_coverage and not item.disclaimer
                                for item in decision.selections)
        status = 'passed' if decision.sufficient and supports_solution else 'insufficient'
        if not supports_solution:
            evaluation['reasons'].append('linked_published_version_not_supporting')
            evaluation['sufficient'] = False
    except Exception as exc:
        status, failure = 'technical_error', getattr(exc, 'code', 'retrieval_failed')
    # Recheck both the operator and original reader after external retrieval. Scope,
    # content ACL, publication and concurrent new insufficiencies can invalidate closure.
    try:
        actor = current_actor(db, user)
        require(actor, 'gap:read')
        require(actor, 'gap:update')
        current_gap, current_task = scoped_task(db, actor, task_id, lock=True)
    except HTTPException:
        db.execute("UPDATE knowledge_gap_verifications SET status='technical_error',evaluation=%s,retrieval=%s,"
                   "failure_code='operator_access_changed',finished_at=now() WHERE id=%s AND status='running'",
                   (Jsonb(evaluation), Jsonb(audit), run['id']))
        db.commit()
        raise
    current_owner = load_identity(db, gap['owner_id'])
    snapshot = db.execute("SELECT active_snapshot_id FROM knowledge_bases WHERE id='default' FOR SHARE").fetchone()
    if (current_task['revision'] != run['task_revision'] or current_gap['revision'] != run['gap_revision']
            or current_owner is None or current_owner.authz_revision != run['owner_revision']
            or not can_read_current(db, current_owner, task['document_id'], expected_version=task['document_version'])
            or not can_read_current(db, actor, task['document_id'], expected_version=task['document_version'])
            or (audit and snapshot['active_snapshot_id'] != audit.get('snapshot_id'))):
        status, failure = 'technical_error', 'verification_context_changed'
    # An expired run cannot overwrite a newer verification's conclusion.
    saved = db.execute('UPDATE knowledge_gap_verifications SET status=%s,evaluation=%s,retrieval=%s,'
                       "failure_code=%s,finished_at=now() WHERE id=%s AND status='running' RETURNING *",
                       (status, Jsonb(evaluation), Jsonb(audit), failure, run['id'])).fetchone()
    if saved is None:
        raise HTTPException(409, '复验执行已过期，请刷新')
    if status == 'passed':
        db.execute("UPDATE knowledge_gap_tasks SET status='resolved',revision=revision+1,updated_at=now() WHERE id=%s", (task_id,))
        db.execute("UPDATE knowledge_gaps SET status='resolved',revision=revision+1,updated_at=now() WHERE id=%s", (gap['id'],))
        task_change(db, task_id, actor, 'verified', {'status': 'resolved', 'verification_id': run['id'],
                                                 'document_id': task['document_id'], 'document_version': task['document_version']})
    view = verification_view(db, actor, saved)
    db.commit()
    return view
