"""Durable recurring intents. A tick can create Preparation, never execution.

Tenant-first locking serializes edits, approval/commit and duplicate deliveries.
The due cursor, unique occurrence and fresh Preparation commit together, so a
worker lost before ACK can safely replay. Beat state is only a wake-up clock.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKeyConstraint, Integer, String, UniqueConstraint, select
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base
from .evidence import append_event, lock_tenant
from .models import Account, new_id
from .preparations import PrepareInput, create_preparation, require_current_role
from .versions import get_version


class Schedule(Base):
    __tablename__ = 'preparation_schedules'
    __table_args__ = (
        UniqueConstraint('id', 'tenant_id', 'project_id'),
        CheckConstraint('interval_seconds >= 60 AND interval_seconds <= 31536000'),
        ForeignKeyConstraint(['version_id', 'tenant_id', 'project_id'],
            ['pipeline_versions.id', 'pipeline_versions.tenant_id', 'pipeline_versions.project_id']),
        ForeignKeyConstraint(['maker_id', 'tenant_id'], ['accounts.id', 'accounts.tenant_id']),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(String(36))
    project_id: Mapped[str] = mapped_column(String(36))
    maker_id: Mapped[str] = mapped_column(String(36))
    version_id: Mapped[str] = mapped_column(String(36))
    tool: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    interval_seconds: Mapped[int] = mapped_column(Integer)
    next_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class ScheduleTrigger(Base):
    __tablename__ = 'preparation_schedule_triggers'
    __table_args__ = (
        UniqueConstraint('schedule_id', 'revision', 'due_at'),
        UniqueConstraint('preparation_id'),
        ForeignKeyConstraint(['schedule_id', 'tenant_id', 'project_id'],
            ['preparation_schedules.id', 'preparation_schedules.tenant_id', 'preparation_schedules.project_id']),
        ForeignKeyConstraint(['preparation_id', 'tenant_id', 'project_id'],
            ['preparations.id', 'preparations.tenant_id', 'preparations.project_id']),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    schedule_id: Mapped[str] = mapped_column(String(36))
    tenant_id: Mapped[str] = mapped_column(String(36))
    project_id: Mapped[str] = mapped_column(String(36))
    revision: Mapped[int] = mapped_column(Integer)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    preparation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    state: Mapped[str] = mapped_column(String(16), default='pending')
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)


class ScheduleInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version_id: str = Field(min_length=1, max_length=36)
    tool: Literal['pipeline.publish', 'pipeline.trial'] = 'pipeline.publish'
    interval_seconds: int = Field(ge=60, le=31536000)
    start_at: AwareDatetime


class ScheduleChange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(ge=1)
    enabled: bool | None = None
    version_id: str | None = Field(default=None, min_length=1, max_length=36)
    interval_seconds: int | None = Field(default=None, ge=60, le=31536000)
    start_at: AwareDatetime | None = None


def schedule_view(row):
    return {key: getattr(row, key) for key in ('id', 'maker_id', 'version_id', 'tool', 'revision',
        'enabled', 'interval_seconds', 'next_due_at', 'created_at')}


def trigger_invalid_reason(db, preparation):
    bound = preparation.frozen['schedule_trigger']
    row = db.get(Schedule, bound['schedule_id'], populate_existing=True)
    trigger = db.get(ScheduleTrigger, bound['trigger_id'], populate_existing=True)
    if (not row or not trigger or not row.enabled or row.revision != bound['revision']
            or row.tenant_id != preparation.tenant_id or row.project_id != preparation.project_id
            or row.maker_id != preparation.maker_id or row.version_id != preparation.version_id
            or row.tool != preparation.tool or trigger.schedule_id != row.id
            or trigger.revision != bound['revision'] or trigger.due_at.isoformat() != bound['due_at']
            or trigger.preparation_id not in (None, preparation.id)):
        return '调度已暂停、修订或触发绑定失效；须重新触发并逐次审批'
    return None


def dispatch_due(session, policy, secret_provider, now=None):
    """Public scheduler use case; at most 100 overdue slots per schedule per wake.

    Late occurrences older than 24h are audited expired rather than renewing an
    approval window. A process/database failure rolls back the cursor for replay.
    Managed preflight denial is a durable occurrence; next tick cannot reuse it.
    """
    now = now or datetime.now(timezone.utc)
    with session() as db:
        due = list(db.execute(select(Schedule.id, Schedule.tenant_id).where(
            Schedule.enabled.is_(True), Schedule.next_due_at <= now).order_by(Schedule.next_due_at)).all())
    processed = 0
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        connector_policy=policy, secret_provider=secret_provider)))
    for schedule_id, tenant_id in due:
        for _ in range(100):
            with session.begin() as db:
                lock_tenant(db, tenant_id)
                row = db.scalar(select(Schedule).where(Schedule.id == schedule_id).with_for_update())
                if not row or not row.enabled or row.next_due_at > now:
                    break
                actor = db.get(Account, row.maker_id)
                occurrence = ScheduleTrigger(schedule_id=row.id, tenant_id=row.tenant_id, project_id=row.project_id,
                    revision=row.revision, due_at=row.next_due_at)
                db.add(occurrence)
                db.flush()
                binding = {'schedule_id': row.id, 'trigger_id': occurrence.id, 'revision': row.revision,
                           'due_at': occurrence.due_at.isoformat()}
                if occurrence.due_at <= now - timedelta(hours=24):
                    occurrence.state, occurrence.reason = 'expired', '触发已迟到超过24小时，不补发授权窗口'
                else:
                    result = create_preparation(db, row.tenant_id, row.project_id,
                        PrepareInput(version_id=row.version_id, tool=row.tool), request, actor, binding)
                    if isinstance(result, JSONResponse):
                        occurrence.state, occurrence.reason = 'denied', '当前资格、资源或冻结事实校验未通过；查看审计证据'
                    else:
                        occurrence.state, occurrence.preparation_id = 'prepared', result['id']
                row.next_due_at += timedelta(seconds=row.interval_seconds)
                append_event(db, actor, 'schedule.triggered', {**binding, 'state': occurrence.state,
                    'reason': occurrence.reason}, row.project_id, preparation_id=occurrence.preparation_id,
                    version_id=row.version_id)
                processed += 1
    return processed


def register_schedule_routes(app, Db, Actor, project_scope):
    prefix = '/api/tenants/{tenant_id}/projects/{project_id}/schedules'

    def scoped(db, actor, tenant_id, project_id, schedule_id):
        project_scope(db, actor, tenant_id, project_id)
        row = db.scalar(select(Schedule).where(Schedule.id == schedule_id, Schedule.tenant_id == tenant_id,
                                              Schedule.project_id == project_id))
        if row is None:
            raise HTTPException(404, '当前项目不存在该调度')
        return row

    @app.post(prefix, status_code=201)
    def create(tenant_id: str, project_id: str, body: ScheduleInput, db: Db, actor: Actor):
        lock_tenant(db, actor.tenant_id)
        project_scope(db, actor, tenant_id, project_id)
        require_current_role(db, tenant_id, project_id, actor.id, 'maker')
        get_version(db, tenant_id, project_id, body.version_id)
        row = Schedule(tenant_id=tenant_id, project_id=project_id, maker_id=actor.id, version_id=body.version_id,
            tool=body.tool, interval_seconds=body.interval_seconds, next_due_at=body.start_at.astimezone(timezone.utc))
        db.add(row)
        db.flush()
        append_event(db, actor, 'schedule.created', schedule_view(row) | {'next_due_at': row.next_due_at.isoformat(),
            'created_at': row.created_at.isoformat()}, project_id, version_id=row.version_id)
        return schedule_view(row)

    @app.get(prefix)
    def listing(tenant_id: str, project_id: str, db: Db, actor: Actor):
        project_scope(db, actor, tenant_id, project_id)
        return [schedule_view(row) for row in db.scalars(select(Schedule).where(Schedule.tenant_id == tenant_id,
            Schedule.project_id == project_id).order_by(Schedule.created_at.desc()))]

    @app.patch(prefix + '/{schedule_id}')
    def change(tenant_id: str, project_id: str, schedule_id: str, body: ScheduleChange, db: Db, actor: Actor):
        lock_tenant(db, actor.tenant_id)
        row = scoped(db, actor, tenant_id, project_id, schedule_id)
        require_current_role(db, tenant_id, project_id, actor.id, 'maker')
        if row.maker_id != actor.id:
            raise HTTPException(403, '仅原申请人可修订调度')
        if row.revision != body.expected_revision:
            raise HTTPException(409, '调度已被修订，请刷新后重试')
        if body.version_id is not None:
            get_version(db, tenant_id, project_id, body.version_id)
        if body.enabled is True and not row.enabled and body.start_at is None:
            raise HTTPException(422, '恢复调度必须明确提供新的 start_at；不会自动补发旧触发时间')
        for key in ('enabled', 'version_id', 'interval_seconds'):
            if getattr(body, key) is not None:
                setattr(row, key, getattr(body, key))
        # A cursor changes only with an explicit new start; edits never replay an old slot.
        if body.start_at is not None:
            row.next_due_at = body.start_at.astimezone(timezone.utc)
        row.revision += 1
        append_event(db, actor, 'schedule.changed', {'schedule_id': row.id, 'revision': row.revision,
                     'enabled': row.enabled, 'version_id': row.version_id}, project_id, version_id=row.version_id)
        return schedule_view(row)

    @app.get(prefix + '/{schedule_id}/triggers')
    def triggers(tenant_id: str, project_id: str, schedule_id: str, db: Db, actor: Actor):
        scoped(db, actor, tenant_id, project_id, schedule_id)
        return [{key: getattr(row, key) for key in ('id', 'schedule_id', 'revision', 'due_at',
            'preparation_id', 'state', 'reason')} for row in db.scalars(select(ScheduleTrigger)
            .where(ScheduleTrigger.schedule_id == schedule_id).order_by(ScheduleTrigger.due_at.desc()))]
