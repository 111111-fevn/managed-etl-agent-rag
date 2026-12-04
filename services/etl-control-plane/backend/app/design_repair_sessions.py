"""HTTP coordinator for bounded repair; reservation checkpoints survive SQL rollback."""
from copy import deepcopy

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from .design_checkpoint import PostgresDesignSaver
from .design_context import conversation_history, record_answer
from .design_repair import MAX_REPAIRS, repair_once
from .design_workflow import build_design_graph
from .evidence import append_event
from .knowledge_contract import KnowledgeRejection, sanitize_knowledge_citations, validate_knowledge_refs
from .model_profiles import ProfileFailure, model_profiles
from .operation_authorization import operation_authorizer
from .studio_plan import assess_plan


class ClarificationInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(ge=1)
    answer: str = Field(min_length=1, max_length=2000)
    plan: dict


class RepairInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(ge=1)
    profile_id: str | None = Field(default=None, min_length=1, max_length=64)
    knowledge_refs: list[dict] = Field(default_factory=list)


def checkpoint_values(db, row):
    saver = PostgresDesignSaver(db.get_bind(), row.id)
    snapshot = saver.get_tuple({'configurable': {'thread_id': row.id}})
    return deepcopy(snapshot.checkpoint.get('channel_values', {})) if snapshot else {}


def repair_projection(db, row):
    state = checkpoint_values(db, row)
    return {
        'conversation_history': conversation_history(state),
        'knowledge_citations': sanitize_knowledge_citations(state.get('knowledge_citations', [])),
        **{key: state.get(key, default) for key, default in (
            ('repair_count', 0), ('repair_history', []), ('human_confirmations', []), ('profile_id', None), ('model_source', None))},
    }


def reconcile_checkpoint(db, row, actor):
    """Call while holding the workflow row lock; never mistake an active call for a crash."""
    state = checkpoint_values(db, row)
    if state.get('status') not in ('ready', 'blocked', 'interrupted', 'failed', 'repairing', 'repair_exhausted', 'human_required'):
        return
    if state.get('status') == 'repairing':
        failure = {'code': 'repair_interrupted'}
        history = [{**item, 'outcome': 'failed', 'failure': failure}
                   if item.get('outcome') == 'repairing' else item for item in state.get('repair_history', [])]
        state.update(status='failed', failure=failure, repair_history=history)
        graph = build_design_graph(None, [], None, PostgresDesignSaver(db.get_bind(), row.id))
        graph.update_state({'configurable': {'thread_id': row.id}}, state, as_node='gate')
    checkpoint_revision = state.get('workflow_revision', row.revision)
    if row.status != state.get('status') or row.plan != state.get('plan') or checkpoint_revision > row.revision:
        row.status, row.failure = state['status'], state.get('failure')
        row.plan, row.assessment = state.get('plan'), state.get('assessment')
        row.questions = state.get('questions', [])
        row.revision = max(row.revision + 1, checkpoint_revision)
    # A final checkpoint can outlive a rolled-back outer SQL transaction.
    from .design_sessions import ensure_workflow_candidate
    ensure_workflow_candidate(db, row, actor)


def register_design_repair_routes(app, Db, Actor, project_scope):
    from .design_sessions import DesignWorkflow, _metadata, workflow_view
    prefix = '/api/tenants/{tenant_id}/projects/{project_id}/studio/workflows'
    authorize = operation_authorizer(project_scope, 'design.denied', '仅 Maker 可发起有限修复')

    @app.post(prefix + '/{workflow_id}/clarify')
    def clarify(tenant_id: str, project_id: str, workflow_id: str, body: ClarificationInput, request: Request, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id, True)
        if denied: return denied
        row = db.scalar(select(DesignWorkflow).where(DesignWorkflow.id == workflow_id,
            DesignWorkflow.tenant_id == tenant_id, DesignWorkflow.project_id == project_id).with_for_update())
        if row is None: raise HTTPException(404, '当前项目不存在该设计会话')
        reconcile_checkpoint(db, row, actor)
        if row.revision != body.expected_revision: raise HTTPException(409, '设计会话修订号已变化，请重新读取')
        state = checkpoint_values(db, row)
        if state.get('status') != 'human_required': raise HTTPException(409, '当前会话不等待人工业务确认')
        from .studio_plan import normalize_plan
        try: plan = normalize_plan(body.plan).model_dump(mode='json')
        except Exception: raise HTTPException(422, '人工方案语法不合法，请按 EtlPlan 结构编辑') from None
        assessment = assess_plan(db, request.app.state.connector_policy, tenant_id, project_id, plan)
        result = {**state, 'plan': plan, 'assessment': assessment, 'questions': [], 'failure': None,
            'status': 'ready' if assessment['passed'] else 'blocked',
            'workflow_revision': row.revision + 1,
            'answers': [*state.get('answers', []), body.answer],
            'conversation_history': record_answer(state, body.answer),
            'human_confirmations': [*state.get('human_confirmations', []), {'actor_id': actor.id,
                'answer': body.answer, 'before': state.get('plan'), 'after': plan, 'assessment': assessment}]}
        # The human supplies the complete approved plan. This path performs no model
        # call and carries the existing repair count/history forward unchanged.
        graph = build_design_graph(None, [], None, PostgresDesignSaver(db.get_bind(), row.id))
        graph.update_state({'configurable': {'thread_id': row.id}}, result, as_node='gate')
        reconcile_checkpoint(db, row, actor)
        return {**workflow_view(row), **repair_projection(db, row)}

    @app.post(prefix + '/{workflow_id}/repair')
    def repair(tenant_id: str, project_id: str, workflow_id: str, body: RepairInput, request: Request, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id, True)
        if denied: return denied
        try:
            knowledge = validate_knowledge_refs(body.knowledge_refs, tenant_id=tenant_id, project_id=project_id)
        except KnowledgeRejection as error:
            append_event(db, actor, 'knowledge.rejected', {'surface': 'design_repair', 'workflow_id': workflow_id,
                'reason': error.reason, 'count': len(body.knowledge_refs)}, project_id)
            return JSONResponse(status_code=422, content={'detail': error.detail, 'code': error.reason})
        row = db.scalar(select(DesignWorkflow).where(DesignWorkflow.id == workflow_id,
            DesignWorkflow.tenant_id == tenant_id, DesignWorkflow.project_id == project_id).with_for_update())
        if row is None: raise HTTPException(404, '当前项目不存在该设计会话')
        reconcile_checkpoint(db, row, actor)
        if row.revision != body.expected_revision: raise HTTPException(409, '设计会话修订号已变化，请重新读取')
        state = checkpoint_values(db, row)
        if state.get('status') != 'blocked' or state.get('repair_count', 0) >= MAX_REPAIRS:
            raise HTTPException(409, '当前会话不可自动修复或已达到两次上限')
        try:
            selected = model_profiles(request).select(body.profile_id or state.get('profile_id'))
        except ProfileFailure as error:
            raise HTTPException(422, detail={'code': error.code}) from None
        metadata = _metadata(db, tenant_id, project_id, row.metadata_refs)
        assess = lambda raw: assess_plan(db, request.app.state.connector_policy, tenant_id, project_id, raw)
        try:
            selected = model_profiles(request).bootstrap_secret(selected, db, request.app.state.secret_provider, tenant_id, project_id)
            provider = selected.provider(secret_provider=request.app.state.secret_provider, db=db,
                tenant_id=tenant_id, project_id=project_id)
        except ProfileFailure as error:
            raise HTTPException(422, detail={'code': error.code}) from None
        graph = build_design_graph(provider, metadata, assess, PostgresDesignSaver(db.get_bind(), row.id))
        config = {'configurable': {'thread_id': row.id}}
        # This commits in a separate saver transaction BEFORE any external call. A
        # killed process leaves repairing + the charged attempt, never a fresh limit.
        count = state.get('repair_count', 0) + 1
        reserved = {**state, 'status': 'repairing', 'repair_count': count, 'workflow_revision': row.revision + 1,
                    'profile_id': selected.id, 'model_source': selected.public(),
                    'repair_history': [*state.get('repair_history', []), {'attempt': count,
                        'before': state.get('plan'), 'after': None, 'assessment': None, 'outcome': 'repairing'}]}
        graph.update_state(config, reserved, as_node='gate')
        result = repair_once(reserved, provider, assess, metadata, reserved=True,
                             knowledge_refs=knowledge.prompt_items, knowledge_fingerprints=knowledge.fingerprints)
        graph.update_state(config, result, as_node='gate')
        row.status, row.failure = result['status'], result.get('failure')
        row.plan, row.assessment, row.questions = result.get('plan'), result.get('assessment'), result.get('questions', [])
        row.revision += 1
        if knowledge.fingerprints:
            append_event(db, actor, 'knowledge.referenced', {'surface': 'design_repair', 'workflow_id': row.id,
                'attempt': count, 'citations': knowledge.fingerprints}, project_id)
        from .design_sessions import ensure_workflow_candidate
        ensure_workflow_candidate(db, row, actor)
        return {**workflow_view(row), **repair_projection(db, row)}
