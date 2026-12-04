from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from psycopg.types.json import Jsonb

from ..auth import CurrentUser
from ..db import Db
from ..knowledge.access import require
from ..organization import organization_change
from .service import (
    candidate_for_review,
    enqueue,
    job_view,
    list_candidates_for_review,
    operation_scope,
    owned_config,
    validate_partition,
)

router = APIRouter(prefix='/faq-mining', tags=['FAQ候选'])


class ConfigInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=100)
    user_ids: list[str] = Field(default_factory=list)
    department_ids: list[str] = Field(default_factory=list)
    enabled: bool = True
    interval_minutes: int = Field(ge=1, le=525600)
    window_days: int = Field(ge=1, le=365)
    min_frequency: int = Field(ge=2)
    semantic_threshold: float = Field(gt=0, le=1, allow_inf_nan=False)


class ConfigUpdate(ConfigInput):
    revision: int = Field(ge=1)


@router.get('/scope')
def scope(db: Db, user: CurrentUser):
    require(user, 'faq:read')
    return operation_scope(db, user.id)


@router.get('/configs')
def configs(db: Db, user: CurrentUser):
    require(user, 'faq:read')
    return {'items': db.execute('SELECT * FROM faq_mining_configs WHERE owner_id=%s ORDER BY created_at,id',
                                (user.id,)).fetchall()}


@router.post('/configs', status_code=201)
def create_config(body: ConfigInput, db: Db, user: CurrentUser):
    with organization_change(db, user, 'faq:mine') as actor:
        validate_partition(db, actor, body.user_ids, body.department_ids)
        row = db.execute('INSERT INTO faq_mining_configs(id,owner_id,name,user_ids,department_ids,enabled,'
                         'interval_minutes,window_days,min_frequency,semantic_threshold) '
                         'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *',
                         (str(uuid4()), actor.id, body.name, sorted(set(body.user_ids)), sorted(set(body.department_ids)),
                          body.enabled, body.interval_minutes, body.window_days, body.min_frequency,
                          body.semantic_threshold)).fetchone()
    return row


@router.put('/configs/{config_id}')
def update_config(config_id: str, body: ConfigUpdate, db: Db, user: CurrentUser):
    with organization_change(db, user, 'faq:mine') as actor:
        row = owned_config(db, actor, config_id, lock=True)
        if row['revision'] != body.revision:
            raise HTTPException(409, '配置已更新，请刷新')
        validate_partition(db, actor, body.user_ids, body.department_ids)
        row = db.execute('UPDATE faq_mining_configs SET name=%s,user_ids=%s,department_ids=%s,enabled=%s,'
                         'interval_minutes=%s,window_days=%s,min_frequency=%s,semantic_threshold=%s,'
                         'revision=revision+1,next_run_at=now(),updated_at=now() WHERE id=%s RETURNING *',
                         (body.name, sorted(set(body.user_ids)), sorted(set(body.department_ids)), body.enabled,
                          body.interval_minutes, body.window_days, body.min_frequency, body.semantic_threshold, config_id)).fetchone()
    return row


class JobInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    config_id: str


@router.post('/jobs', status_code=202)
def create_job(body: JobInput, db: Db, user: CurrentUser,
               idempotency_key: str = Header(min_length=1, max_length=200)):
    with organization_change(db, user, 'faq:mine') as actor:
        config = owned_config(db, actor, body.config_id, lock=True)
        validate_partition(db, actor, config['user_ids'], config['department_ids'])
        row = enqueue(db, config, idempotency_key, 'manual', datetime.now(timezone.utc))
    return row


@router.get('/jobs')
def jobs(db: Db, user: CurrentUser):
    require(user, 'faq:read')
    return {'items': [job_view(row) for row in db.execute(
        'SELECT * FROM faq_mining_jobs WHERE owner_id=%s ORDER BY created_at DESC,id DESC LIMIT 100', (user.id,)).fetchall()]}


@router.get('/jobs/{job_id}')
def job(job_id: str, db: Db, user: CurrentUser):
    require(user, 'faq:read')
    row = db.execute('SELECT * FROM faq_mining_jobs WHERE id=%s AND owner_id=%s', (job_id,user.id)).fetchone()
    if not row:
        raise HTTPException(404, '任务不存在')
    return job_view(row)


class RetryInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    attempt: int = Field(ge=1)


@router.post('/jobs/{job_id}/retry', status_code=202)
def retry(job_id: str, body: RetryInput, db: Db, user: CurrentUser):
    with organization_change(db, user, 'faq:mine') as actor:
        row = db.execute('SELECT * FROM faq_mining_jobs WHERE id=%s AND owner_id=%s FOR UPDATE',
                         (job_id,actor.id)).fetchone()
        if not row:
            raise HTTPException(404, '任务不存在')
        if row['status'] != 'failed' or row['attempt'] != body.attempt:
            raise HTTPException(409, '仅能重试当前失败版本')
        config = owned_config(db, actor, row['config_id'])
        validate_partition(db, actor, config['user_ids'], config['department_ids'])
        db.execute("UPDATE faq_mining_jobs SET status='queued',error_code=NULL,finished_at=NULL WHERE id=%s", (job_id,))
        row['status'],row['error_code'],row['finished_at'] = 'queued',None,None
    return job_view(row)


@router.get('/candidates')
def candidates(db: Db, user: CurrentUser, page: int = Query(1, ge=1), page_size: int = Query(20,ge=1,le=100)):
    views = list_candidates_for_review(db, user)
    return {'items': views[(page-1)*page_size:page*page_size], 'total': len(views)}


@router.get('/candidates/{candidate_id}')
def candidate(candidate_id: str, db: Db, user: CurrentUser):
    return candidate_for_review(db, user, candidate_id)[1]


class EditInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=1)
    question: str = Field(min_length=1,max_length=4000)
    answer: str = Field(min_length=1,max_length=40000)


class RejectInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=1)
    reason: str = Field(min_length=1,max_length=2000)


def review(db, actor, candidate_id, body, action):
    row, view = candidate_for_review(db, actor, candidate_id, lock=True)
    if row['revision'] != body.revision or row['status'] == 'published':
        raise HTTPException(409, '候选已更新或发布，请刷新')
    question, answer = (body.question, body.answer) if action == 'edit' else (row['question'],row['answer'])
    db.execute('UPDATE faq_candidates SET question=%s,answer=%s,status=%s,revision=revision+1,reviewed_by=%s,'
               'reviewed_at=now(),review_scope=%s,review_evidence=%s,updated_at=now() WHERE id=%s',
               (question,answer,'edited' if action == 'edit' else 'rejected',actor.id,
                Jsonb(view['member_request_ids']),Jsonb(view['evidence_ids']),candidate_id))
    db.execute('INSERT INTO faq_candidate_reviews(id,candidate_id,actor_id,action,revision_before,revision_after,'
               'question,answer,reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
               (str(uuid4()),candidate_id,actor.id,action,row['revision'],row['revision']+1,
                body.question if action == 'edit' else None,body.answer if action == 'edit' else None,
                body.reason if action == 'reject' else None))
    return candidate_for_review(db, actor, candidate_id)[1]


@router.put('/candidates/{candidate_id}')
def edit_candidate(candidate_id: str, body: EditInput, db: Db, user: CurrentUser):
    with organization_change(db, user, 'faq:update') as actor:
        view = review(db, actor, candidate_id, body, 'edit')
    return view


@router.post('/candidates/{candidate_id}/reject')
def reject_candidate(candidate_id: str, body: RejectInput, db: Db, user: CurrentUser):
    with organization_change(db, user, 'faq:reject') as actor:
        view = review(db, actor, candidate_id, body, 'reject')
    return view
