from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from ..auth import CurrentUser
from ..db import Db
from ..knowledge.access import current_actor, require
from .service import dashboard

router = APIRouter(prefix='/analytics', tags=['运营看板'])


class VisitInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    event_id: UUID


def clock(request):
    return getattr(request.app.state, 'analytics_clock', lambda: datetime.now(timezone.utc))()


@router.post('/visits', status_code=201)
def visit(body: VisitInput, request: Request, db: Db, user: CurrentUser):
    actor = current_actor(db, user)
    require(actor, 'chat:use')
    db.execute('INSERT INTO analytics_visits(event_id,owner_id,occurred_at) VALUES(%s,%s,%s) '
               'ON CONFLICT(event_id) DO NOTHING', (body.event_id, actor.id, clock(request)))
    saved = db.execute('SELECT owner_id FROM analytics_visits WHERE event_id=%s', (body.event_id,)).fetchone()
    if saved['owner_id'] != actor.id:
        raise HTTPException(409, '访问事件冲突')
    db.commit()
    return {'event_id': body.event_id}


@router.get('/dashboard')
def read_dashboard(request: Request, db: Db, user: CurrentUser,
                   period: Literal['day', 'week', 'month'] = 'week', owner_id: str | None = None):
    actor = current_actor(db, user)
    require(actor, 'analytics:read')
    return dashboard(db, actor, clock(request), period, owner_id=owner_id)


@router.get('/details')
def read_details(request: Request, db: Db, user: CurrentUser,
                 period: Literal['day', 'week', 'month'] = 'week', owner_id: str | None = None):
    actor = current_actor(db, user)
    require(actor, 'analytics:read')
    return dashboard(db, actor, clock(request), period, details=True, owner_id=owner_id)


@router.get('/scope')
def read_scope(db: Db, user: CurrentUser):
    from .access import scope
    actor = current_actor(db, user)
    require(actor, 'analytics:read')
    clause, args = scope(db, actor)
    rows = db.execute('SELECT u.id,u.username,u.display_name FROM users u CROSS JOIN LATERAL '
                      f'(SELECT u.id AS owner_id) t WHERE {clause} AND u.enabled ORDER BY u.username', args).fetchall()
    return {'users': rows}
