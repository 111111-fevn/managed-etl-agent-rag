"""Project-scoped natural-language design workflow HTTP boundary."""
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import DateTime, ForeignKeyConstraint, Integer, JSON, String, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, mapped_column
from langgraph.types import Command

from .db import Base
from .connectors import get_connection, get_profile
from .design_checkpoint import PostgresDesignSaver
from .evidence import append_event
from .design_provider import ModelFailure
from .knowledge_contract import KnowledgeRejection, validate_knowledge_refs
from .model_profiles import ProfileFailure, model_profiles
from .design_workflow import build_design_graph
from .operation_authorization import operation_authorizer
from .studio import Candidate
from .studio_plan import assess_plan
from .models import new_id


class DesignWorkflow(Base):
    __tablename__ = 'design_workflows'
    __table_args__ = (
        UniqueConstraint('id', 'tenant_id', 'project_id'),
        ForeignKeyConstraint(['project_id', 'tenant_id'], ['projects.id', 'projects.tenant_id']),
        ForeignKeyConstraint(['owner_id', 'tenant_id'], ['accounts.id', 'accounts.tenant_id']),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(String(36))
    project_id: Mapped[str] = mapped_column(String(36))
    owner_id: Mapped[str] = mapped_column(String(36))
    name: Mapped[str] = mapped_column(String(100))
    requirement: Mapped[str] = mapped_column(String(8000))
    metadata_refs: Mapped[list] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), default='running')
    revision: Mapped[int] = mapped_column(Integer, default=1)
    questions: Mapped[list] = mapped_column(JSON, default=list)
    failure: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    plan: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    assessment: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    candidate_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class MetadataRef(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    profile_id: str = Field(min_length=1, max_length=36)
    table: str = Field(min_length=1, max_length=128)


class WorkflowInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=100)
    requirement: str = Field(min_length=1, max_length=8000)
    metadata: list[MetadataRef] = Field(min_length=1, max_length=8)
    profile_id: str | None = Field(default=None, min_length=1, max_length=64)
    knowledge_refs: list[dict] = Field(default_factory=list)


class ResumeInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(ge=1)
    answer: str = Field(min_length=1, max_length=2000)
    knowledge_refs: list[dict] = Field(default_factory=list)


def workflow_view(row, db=None):
    result = {key: getattr(row, key) for key in ('id', 'tenant_id', 'project_id', 'owner_id', 'name', 'requirement',
        'metadata_refs', 'status', 'revision', 'questions', 'failure', 'plan', 'assessment', 'candidate_id', 'created_at', 'updated_at')}
    if db is not None:
        from .design_repair_sessions import repair_projection
        result.update(repair_projection(db, row))
    return result


def _metadata(db, tenant_id, project_id, refs):
    result = []
    for ref in refs:
        if set(ref) - {'profile_id', 'table'}:
            raise HTTPException(422, '元数据引用字段不合法')
        profile = get_profile(db, tenant_id, project_id, ref.get('profile_id', ''))
        connection = get_connection(db, tenant_id, project_id, profile.connection_id)
        table_name = ref.get('table')
        tables = {table['name']: table for table in (profile.content or {}).get('tables', [])}
        if table_name not in tables:
            raise HTTPException(422, '元数据档案中不存在该表')
        table = tables[table_name]
        result.append({'profile_id': profile.id, 'connection_id': connection.id, 'kind': connection.kind,
            'direction': connection.direction, 'tables': [{'name': table['name'], 'columns': [
                {key: column[key] for key in ('name', 'type', 'nullable', 'key') if key in column}
                for column in table.get('columns', [])]}]})
    return result


def _provider(request, db, tenant_id, project_id, profile_id=None):
    provider = getattr(request.app.state, 'design_provider', None)
    if provider is not None:
        return provider, None, {'source': 'injected_test_provider', 'fallback': False}
    from .model_profiles import resolve_profile
    selected = resolve_profile(request, db, tenant_id, project_id, profile_id)
    return selected.provider(secret_provider=request.app.state.secret_provider, db=db,
                            tenant_id=tenant_id, project_id=project_id), selected.id, selected.public()


def ensure_workflow_candidate(db, row, actor):
    """Business fact and safe evidence share the caller transaction and row lock."""
    if row.status != 'ready' or row.candidate_id is not None:
        return
    if not row.assessment or not row.assessment.get('passed'):
        row.status = 'blocked'
        return
    candidate = Candidate(tenant_id=row.tenant_id, project_id=row.project_id, owner_id=row.owner_id,
        name=row.name, plan=row.assessment['normalized_plan'], assessment=row.assessment)
    db.add(candidate)
    db.flush()
    row.candidate_id = candidate.id
    append_event(db, actor, 'studio.candidate_created', {'candidate_id': candidate.id,
        'revision': candidate.revision, 'passed': True, 'workflow_id': row.id,
        'workflow_revision': row.revision}, row.project_id)


def _run(db, request, row, actor, answer=None, profile_id=None, knowledge=None):
    metadata = _metadata(db, row.tenant_id, row.project_id, row.metadata_refs)
    # Use the request transaction bind so isolated fixtures and tenant schema stay scoped.
    saver = PostgresDesignSaver(db.get_bind(), row.id)
    config = {'configurable': {'thread_id': row.id}}
    try:
        from .design_repair_sessions import checkpoint_values
        saved = checkpoint_values(db, row) if answer is not None else {}
        provider, selected_id, source = _provider(request, db, row.tenant_id, row.project_id, profile_id or saved.get('profile_id'))
        graph = build_design_graph(
            provider,
            metadata,
            lambda plan: assess_plan(db, request.app.state.connector_policy, row.tenant_id, row.project_id, plan),
            saver,
            knowledge_refs=knowledge.prompt_items if knowledge else None,
            knowledge_fingerprints=knowledge.fingerprints if knowledge else None,
        )
        result = graph.invoke(Command(resume=answer), config) if answer is not None else graph.invoke({
            'requirement': row.requirement, 'answers': [], 'rounds': 0, 'repair_count': 0,
            'repair_history': [], 'human_confirmations': [], 'conversation_history': [],
            'knowledge_citations': [], 'profile_id': selected_id,
            'model_source': source, 'workflow_revision': row.revision}, config)
    except (ModelFailure, ProfileFailure) as error:
        row.status, row.failure, row.questions = 'failed', {'code': error.code}, []
        return
    if '__interrupt__' in result:
        row.status = 'interrupted'
        row.questions = result['__interrupt__'][0].value.get('questions', [])
    else:
        row.status = result.get('status', 'failed')
        row.questions = result.get('questions', [])
        row.failure = result.get('failure')
        row.plan, row.assessment = result.get('plan'), result.get('assessment')


def register_design_routes(app, Db, Actor, project_scope):
    prefix = '/api/tenants/{tenant_id}/projects/{project_id}/studio/workflows'
    authorize = operation_authorizer(project_scope, 'studio.denied', '仅当前项目 Maker 可使用自然语言设计')

    @app.post(prefix, status_code=201)
    def create(tenant_id: str, project_id: str, body: WorkflowInput, request: Request, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id, True)
        if denied: return denied
        try:
            knowledge = validate_knowledge_refs(body.knowledge_refs, tenant_id=tenant_id, project_id=project_id)
        except KnowledgeRejection as error:
            append_event(db, actor, 'knowledge.rejected', {'surface': 'design_create', 'reason': error.reason,
                'count': len(body.knowledge_refs)}, project_id)
            return JSONResponse(status_code=422, content={'detail': error.detail, 'code': error.reason})
        row = DesignWorkflow(tenant_id=tenant_id, project_id=project_id, owner_id=actor.id,
            name=body.name, requirement=body.requirement, metadata_refs=[item.model_dump() for item in body.metadata])
        db.add(row); db.flush()
        try: _run(db, request, row, actor, profile_id=body.profile_id, knowledge=knowledge)
        except HTTPException: raise
        except Exception:
            row.status, row.failure, row.questions = 'failed', {'code': 'workflow_unavailable'}, []
        if knowledge.fingerprints:
            append_event(db, actor, 'knowledge.referenced', {'surface': 'design_create', 'workflow_id': row.id,
                'workflow_revision': row.revision, 'citations': knowledge.fingerprints}, project_id)
        ensure_workflow_candidate(db, row, actor)
        return workflow_view(row, db)

    @app.get(prefix)
    def list_workflows(tenant_id: str, project_id: str, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id)
        if denied: return denied
        rows = db.scalars(select(DesignWorkflow).where(DesignWorkflow.tenant_id == tenant_id,
            DesignWorkflow.project_id == project_id).order_by(DesignWorkflow.updated_at.desc(), DesignWorkflow.id).with_for_update())
        from .design_repair_sessions import reconcile_checkpoint
        result = []
        for row in rows:
            reconcile_checkpoint(db, row, actor)
            result.append(workflow_view(row, db))
        return result

    @app.get(prefix + '/{workflow_id}')
    def get(tenant_id: str, project_id: str, workflow_id: str, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id)
        if denied: return denied
        row = db.scalar(select(DesignWorkflow).where(DesignWorkflow.id == workflow_id,
            DesignWorkflow.tenant_id == tenant_id, DesignWorkflow.project_id == project_id).with_for_update())
        if row is None: raise HTTPException(404, '当前项目不存在该设计会话')
        from .design_repair_sessions import reconcile_checkpoint
        reconcile_checkpoint(db, row, actor)
        return workflow_view(row, db)

    @app.post(prefix + '/{workflow_id}/resume')
    def resume(tenant_id: str, project_id: str, workflow_id: str, body: ResumeInput, request: Request, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id, True)
        if denied: return denied
        try:
            knowledge = validate_knowledge_refs(body.knowledge_refs, tenant_id=tenant_id, project_id=project_id)
        except KnowledgeRejection as error:
            append_event(db, actor, 'knowledge.rejected', {'surface': 'design_resume', 'workflow_id': workflow_id,
                'reason': error.reason, 'count': len(body.knowledge_refs)}, project_id)
            return JSONResponse(status_code=422, content={'detail': error.detail, 'code': error.reason})
        row = db.scalar(select(DesignWorkflow).where(DesignWorkflow.id == workflow_id,
            DesignWorkflow.tenant_id == tenant_id, DesignWorkflow.project_id == project_id).with_for_update())
        if row is None: raise HTTPException(404, '当前项目不存在该设计会话')
        from .design_repair_sessions import reconcile_checkpoint
        reconcile_checkpoint(db, row, actor)
        if row.revision != body.expected_revision: raise HTTPException(409, '设计会话修订号已变化，请重新读取')
        if row.status != 'interrupted': raise HTTPException(409, '当前设计会话不等待澄清')
        row.revision += 1
        _run(db, request, row, actor, body.answer, knowledge=knowledge)
        if knowledge.fingerprints:
            append_event(db, actor, 'knowledge.referenced', {'surface': 'design_resume', 'workflow_id': row.id,
                'workflow_revision': row.revision, 'citations': knowledge.fingerprints}, project_id)
        ensure_workflow_candidate(db, row, actor)
        return workflow_view(row, db)
