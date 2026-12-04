"""Persistent generation-only Benchmark. No Candidate, execution, or publication authority."""
from copy import deepcopy
from datetime import datetime, timezone
from typing import Literal

from fastapi import Body, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import DateTime, ForeignKeyConstraint, JSON, String, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from .connector_policy import fingerprint
from .connectors import get_connection, get_profile

from .db import Base
from .design_provider import ModelFailure
from .design_repair import MAX_REPAIRS, _context_plan, _protected_changes
from .evidence import append_event
from .generation_cases import CASES, DATASET_SHA256, DATASET_VERSION, dataset_view, expected_plan, requirement
from .knowledge_contract import KnowledgeRejection, validate_knowledge_refs
from .model_profiles import ProfileFailure, model_profiles, resolve_profile
from .models import new_id
from .studio_plan import VERSIONS, Mapping, assess_plan, column_type, normalize_plan


class GenerationEvaluation(Base):
    __tablename__ = 'generation_evaluations'
    __table_args__ = (
        ForeignKeyConstraint(['project_id', 'tenant_id'], ['projects.id', 'projects.tenant_id']),
        ForeignKeyConstraint(['owner_id', 'tenant_id'], ['accounts.id', 'accounts.tenant_id']),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(String(36))
    project_id: Mapped[str] = mapped_column(String(36))
    owner_id: Mapped[str] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(24), default='pending')
    conditions: Mapped[dict] = mapped_column(JSON)
    cases: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class BindingInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: dict
    target: dict
    mappings: list[Mapping] = Field(min_length=1, max_length=64)
    text_field: str = Field(min_length=1, max_length=64)


class EvaluationInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    model_profile_id: str = Field(min_length=1, max_length=64)
    bindings: dict[str, BindingInput]
    knowledge_mode: Literal['none', 'external_rag'] = 'none'


class BenchmarkNextInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    knowledge_refs: list[dict] = Field(default_factory=list)


def score_plan(raw, expected, assess):
    """Success is the conjunction of deterministic gates and full business equivalence."""
    assessment = assess(raw)
    syntax = next((gate['passed'] for gate in assessment['gates'] if gate['gate'] == 'syntax'), False)
    try:
        actual = normalize_plan(raw).model_dump()
        wanted = normalize_plan(expected).model_dump()
        differences = [key for key in wanted if fingerprint(actual[key]) != fingerprint(wanted[key])]
    except ValidationError:
        differences = ['plan']
    return {'syntax_passed': syntax, 'gates_passed': assessment['passed'],
            'semantic_passed': not differences, 'correct': assessment['passed'] and not differences,
            'semantic_differences': differences,
            'failed_gates': [{'gate': item['gate'], 'codes': sorted({error.get('code', 'gate_failed')
                              for error in item.get('errors', [])})}
                             for item in assessment['gates'] if not item['passed']],
            'artifact_sha256': fingerprint(raw)}


def run_case(case, provider, assess, *, knowledge_refs=None, knowledge_fingerprints=None):
    """Initial generation plus <=2 technical repairs; business changes cannot be accepted."""
    result = deepcopy(case)
    attempts = []
    previous = None
    for number in range(MAX_REPAIRS + 1):
        context = {'purpose': 'generation_benchmark' if number == 0 else 'technical_repair',
                   'requirement': case['requirement'], 'metadata': case['metadata']}
        if knowledge_refs:
            context['knowledge_references'] = knowledge_refs
        if number:
            context.update(plan=_context_plan(previous), attempt=number,
                failed_gates=[item['gate'] for item in attempts[-1]['failed_gates']],
                constraints='只能修复技术格式；不得改变原有源/目标、映射对、预算、质量、清洗、过滤、增量或允许空结果的业务选择。')
            context['plan']['tools'] = [tool for tool in previous.get('tools', [])
                                       if tool in ('mysql.read', 'postgresql.read', 'csv.read', 'doris.write')]
        try:
            proposal = provider.propose(context)
            raw = proposal.plan
            if raw is None:
                attempts.append({'attempt': number, 'correct': False, 'syntax_passed': False,
                                 'gates_passed': False, 'semantic_passed': False,
                                 'semantic_differences': [], 'failed_gates': [],
                                 'failure': 'business_clarification'})
                break
            scored = score_plan(raw, case['expected'], assess)
            scored['attempt'] = number
            if number:
                changed = _protected_changes(previous, raw)
                if changed:
                    scored.update(correct=False, failure='protected_change', protected_changes=changed)
            attempts.append(scored)
            if scored['correct'] or scored.get('failure') or (scored['syntax_passed'] and not scored['semantic_passed']):
                break
            previous = raw
        except ModelFailure as error:
            attempts.append({'attempt': number, 'correct': False, 'syntax_passed': False,
                             'gates_passed': False, 'semantic_passed': False,
                             'semantic_differences': [], 'failed_gates': [], 'failure': error.code})
            break
    result.update(status='completed', attempts=attempts, first_correct=attempts[0]['correct'],
                  final_correct=attempts[-1]['correct'], repair_count=len(attempts) - 1,
                  knowledge_citations=list(knowledge_fingerprints or []),
                  finished_at=datetime.now(timezone.utc).isoformat())
    return result


def summary(cases, real_model, knowledge_mode='none'):
    denominator = len(cases)
    completed = sum(item['status'] == 'completed' for item in cases)
    first = sum(item.get('first_correct', False) for item in cases)
    final = sum(item.get('final_correct', False) for item in cases)
    complete = all(item['status'] == 'completed' and not any(
        attempt.get('failure') == 'interrupted_or_not_run' for attempt in item.get('attempts', [])) for item in cases)
    source_kind_counts = {}
    cases_with_knowledge = 0
    total_citations = 0
    for item in cases:
        citations = item.get('knowledge_citations') or []
        if citations:
            cases_with_knowledge += 1
            total_citations += len(citations)
            for citation in citations:
                kind = citation.get('source_kind')
                if isinstance(kind, str):
                    source_kind_counts[kind] = source_kind_counts.get(kind, 0) + 1
    return {'denominator': denominator, 'completed': completed,
            'first_correct': first, 'final_correct': final,
            'first_accuracy': first / denominator, 'final_accuracy': final / denominator,
            'max_repairs': MAX_REPAIRS, 'target_accuracy': 0.9,
            'real_model': real_model, 'target_met': real_model and complete and final / denominator >= 0.9,
            'scope': 'generation_only', 'execution_accuracy': None,
            'knowledge_mode': knowledge_mode,
            'knowledge_summary': {
                'mode': knowledge_mode,
                'cases_with_knowledge': cases_with_knowledge,
                'total_citations': total_citations,
                'avg_citations_per_completed_case': (total_citations / completed) if completed else 0.0,
                'source_kind_counts': source_kind_counts,
            }}


def report_view(row, detail=True):
    result = {key: getattr(row, key) for key in ('id', 'tenant_id', 'project_id', 'owner_id', 'status',
                                               'conditions', 'created_at', 'updated_at')}
    result['summary'] = summary(row.cases, row.conditions['real_model'],
                                row.conditions.get('knowledge_mode', 'none'))
    if detail:
        result['cases'] = row.cases
    return result


def get_report(db, tenant_id, project_id, report_id, lock=False):
    query = select(GenerationEvaluation).where(GenerationEvaluation.id == report_id,
        GenerationEvaluation.tenant_id == tenant_id, GenerationEvaluation.project_id == project_id)
    row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, '生成 Benchmark 报告不存在')
    return row


def freeze_binding(db, tenant_id, project_id, kind, body):
    from .design_sessions import MetadataRef, _metadata
    refs = [MetadataRef.model_validate(body.source).model_dump(), MetadataRef.model_validate(body.target).model_dump()]
    source, target = _metadata(db, tenant_id, project_id, refs)
    if source['kind'] != kind or source['direction'] != 'source' or target['kind'] != 'doris' or target['direction'] != 'target':
        raise HTTPException(422, 'Benchmark 必须绑定对应类型真实源 Profile 与 Doris 目标 Profile')
    mapped = {item.target: item.source for item in body.mappings}
    columns = {column['name']: column for column in source['tables'][0]['columns']}
    target_columns = {column['name']: column for column in target['tables'][0]['columns']}
    if set(mapped) != set(target_columns) or len(mapped) != len(body.mappings) or any(name not in columns for name in mapped.values()):
        raise HTTPException(422, '映射必须无重复地覆盖所有目标字段，并引用真实源字段')
    field = body.text_field
    source_field = mapped.get(field)
    if (source_field is None or columns[source_field].get('key') == 'PRI'
            or any(column_type(column['type']) is None or column_type(column['type'])[0] != 'text'
                   for column in (columns[source_field], target_columns[field]))):
        raise HTTPException(422, '请指定已映射且不是源主键的文本目标字段')
    def asset(metadata):
        return {'connection_id': metadata['connection_id'], 'profile_id': metadata['profile_id'],
                'table': metadata['tables'][0]['name']}
    return {'source': asset(source), 'target': asset(target), 'text_field': field,
            'mappings': [item.model_dump() for item in body.mappings],
            'base_quality': [{'kind': 'not_null', 'field': target_name} for target_name, source_name in mapped.items()
                             if columns[source_name].get('nullable') and not target_columns[target_name].get('nullable')],
            'metadata': [source, target], 'schema_sha256': fingerprint([source, target])}


def profile_conditions(request, db, tenant_id, project_id, profile_id):
    selected = resolve_profile(request, db, tenant_id, project_id, profile_id)
    from .models import SecretReference
    reference = db.get(SecretReference, selected.secret_reference_id)
    # Freeze opaque endpoint digest and credential version, never their values.
    return selected, {**selected.public(), 'endpoint_sha256': fingerprint(selected.endpoint),
                       'secret_reference_id': reference.id, 'secret_version': reference.version}


def register_generation_benchmark_routes(app, Db, Actor, project_scope):
    prefix = '/api/tenants/{tenant_id}/projects/{project_id}/benchmarks/generation'

    def authorize(db, actor, tenant_id, project_id):
        membership = project_scope(db, actor, tenant_id, project_id)
        if 'security_checker' not in membership.roles:
            append_event(db, actor, 'benchmark.generation_denied', {'reason': 'security_checker_required'}, project_id)
            return JSONResponse(status_code=403, content={'detail': '仅当前项目安全 Checker 可发起生成 Benchmark'})
        return None

    @app.get(prefix + '/dataset')
    def dataset(tenant_id: str, project_id: str, db: Db, actor: Actor):
        project_scope(db, actor, tenant_id, project_id)
        return dataset_view()

    @app.get(prefix + '/model-profiles')
    def profiles(tenant_id: str, project_id: str, request: Request, db: Db, actor: Actor):
        project_scope(db, actor, tenant_id, project_id)
        try:
            return model_profiles(request).public()
        except ProfileFailure as error:
            raise HTTPException(503, error.code) from None

    @app.post(prefix + '/reports', status_code=201)
    def create(tenant_id: str, project_id: str, body: EvaluationInput, request: Request, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id)
        if denied is not None:
            return denied
        if set(body.bindings) != {'mysql', 'postgresql', 'csv'}:
            raise HTTPException(422, '固定用例集要求同时绑定 MySQL、PostgreSQL 与 CSV，不能删减分母')
        bindings = {kind: freeze_binding(db, tenant_id, project_id, kind, value) for kind, value in body.bindings.items()}
        try:
            _, model = profile_conditions(request, db, tenant_id, project_id, body.model_profile_id)
        except ProfileFailure as error:
            raise HTTPException(503, error.code) from None
        cases = []
        for case in CASES:
            binding = bindings[case['source_kind']]
            expected = expected_plan(case, binding)
            assessment = assess_plan(db, request.app.state.connector_policy, tenant_id, project_id, expected)
            if not assessment['passed']:
                raise HTTPException(422, {'message': '真实 Profile 绑定不能通过现有确定性门禁，请修正测试资产',
                    'case_id': case['id'], 'failed_gates': [gate['gate'] for gate in assessment['gates'] if not gate['passed']]})
            cases.append({**case, 'status': 'pending', 'requirement': requirement(case, expected),
                          'expected': expected, 'metadata': binding['metadata'], 'attempts': [],
                          'schema_sha256': binding['schema_sha256']})
        conditions = {'dataset_version': DATASET_VERSION, 'dataset_sha256': DATASET_SHA256,
                      'bound_dataset_sha256': fingerprint(cases), 'denominator': len(CASES),
                      'model': model, 'compiler_versions': deepcopy(VERSIONS),
                      'real_model': getattr(request.app.state, 'design_provider', None) is None,
                      'provider_source': 'managed_model' if getattr(request.app.state, 'design_provider', None) is None else 'injected_test_provider',
                      'knowledge_mode': body.knowledge_mode,
                      'generation_parameters': {'temperature': 0, 'max_tokens': 4096},
                      'max_repairs': MAX_REPAIRS, 'bindings': bindings,
                      'limitations': ['仅生成评估；不运行引擎、不发布数据', '业务语义不符不得通过技术修复改变业务选择',
                                      '失败、中断及未运行用例始终计入固定分母；重试需新建报告']}
        row = GenerationEvaluation(tenant_id=tenant_id, project_id=project_id, owner_id=actor.id,
                                   conditions=conditions, cases=cases)
        db.add(row)
        db.flush()
        append_event(db, actor, 'benchmark.generation_created', {'report_id': row.id,
            'dataset_version': DATASET_VERSION, 'bound_dataset_sha256': conditions['bound_dataset_sha256'],
            'denominator': len(CASES), 'real_model': conditions['real_model'],
            'knowledge_mode': body.knowledge_mode}, project_id)
        return report_view(row)

    @app.get(prefix + '/reports')
    def reports(tenant_id: str, project_id: str, db: Db, actor: Actor):
        project_scope(db, actor, tenant_id, project_id)
        return [report_view(row, False) for row in db.scalars(select(GenerationEvaluation).where(
            GenerationEvaluation.tenant_id == tenant_id, GenerationEvaluation.project_id == project_id)
            .order_by(GenerationEvaluation.created_at.desc()).limit(100))]

    @app.get(prefix + '/reports/{report_id}')
    def detail(tenant_id: str, project_id: str, report_id: str, db: Db, actor: Actor):
        project_scope(db, actor, tenant_id, project_id)
        return report_view(get_report(db, tenant_id, project_id, report_id))

    @app.post(prefix + '/reports/{report_id}/next')
    def next_case(
        tenant_id: str,
        project_id: str,
        report_id: str,
        request: Request,
        db: Db,
        actor: Actor,
        body: BenchmarkNextInput | None = Body(default=None),
    ):
        denied = authorize(db, actor, tenant_id, project_id)
        if denied is not None:
            return denied
        raw_refs = body.knowledge_refs if body is not None else []
        # Reserve an entire case durably BEFORE external model calls. A process
        # interruption never replays it and cannot replenish its repair allowance.
        with Session(db.get_bind()) as work, work.begin():
            row = get_report(work, tenant_id, project_id, report_id, True)
            if row.status in ('completed', 'finalized'):
                return report_view(row)
            if any(case['status'] == 'running' for case in row.cases):
                raise HTTPException(409, '该报告已有调用中或中断的用例；等待响应或结束本次报告，不能重放')
            knowledge_mode = row.conditions.get('knowledge_mode', 'none')
            if knowledge_mode == 'none' and raw_refs:
                append_event(work, actor, 'knowledge.rejected', {'surface': 'generation_benchmark',
                    'report_id': report_id, 'reason': 'mode_disallowed', 'count': len(raw_refs)}, project_id)
                return JSONResponse(status_code=422, content={
                    'detail': 'knowledge_mode=none 模式下严禁传入外部知识引用，防止污染无 RAG 基线',
                    'code': 'mode_disallowed'})
            try:
                knowledge = validate_knowledge_refs(raw_refs, tenant_id=tenant_id, project_id=project_id)
            except KnowledgeRejection as error:
                append_event(work, actor, 'knowledge.rejected', {'surface': 'generation_benchmark',
                    'report_id': report_id, 'reason': error.reason, 'count': len(raw_refs)}, project_id)
                return JSONResponse(status_code=422, content={'detail': error.detail, 'code': error.reason})
            index = next(index for index, case in enumerate(row.cases) if case['status'] == 'pending')
            case = deepcopy(row.cases[index])
            conditions = deepcopy(row.conditions)
            items = deepcopy(row.cases)
            items[index].update(status='running', started_at=datetime.now(timezone.utc).isoformat())
            row.cases, row.status = items, 'running'
        with Session(db.get_bind()) as work, work.begin():
            try:
                selected, current = profile_conditions(request, work, tenant_id, project_id, conditions['model']['id'])
                if (current != conditions['model'] or VERSIONS != conditions['compiler_versions']
                        or (getattr(request.app.state, 'design_provider', None) is None) != conditions['real_model']):
                    raise ProfileFailure('configuration_changed')
                provider = getattr(request.app.state, 'design_provider', None) or selected.provider(
                    secret_provider=request.app.state.secret_provider, db=work, tenant_id=tenant_id, project_id=project_id)
                completed = run_case(
                    case,
                    provider,
                    lambda raw: assess_plan(work, request.app.state.connector_policy, tenant_id, project_id, raw),
                    knowledge_refs=knowledge.prompt_items,
                    knowledge_fingerprints=knowledge.fingerprints,
                )
            except (ProfileFailure, ModelFailure) as error:
                completed = {**case, 'status': 'completed', 'first_correct': False, 'final_correct': False,
                             'repair_count': 0, 'knowledge_citations': list(knowledge.fingerprints),
                             'attempts': [{'attempt': 0, 'correct': False, 'failure': error.code}]}
        with Session(db.get_bind()) as work, work.begin():
            row = get_report(work, tenant_id, project_id, report_id, True)
            if row.status == 'finalized':
                return report_view(row)
            items = deepcopy(row.cases)
            items[index] = completed
            row.cases = items
            row.status = 'completed' if all(item['status'] == 'completed' for item in items) else 'running'
            event_facts = {
                'report_id': row.id,
                'case_id': case['id'],
                'first_correct': completed['first_correct'],
                'final_correct': completed['final_correct'],
                'repair_count': completed['repair_count'],
                'knowledge_mode': conditions.get('knowledge_mode', 'none'),
                'knowledge_citation_count': len(completed.get('knowledge_citations', [])),
            }
            if completed.get('knowledge_citations'):
                event_facts['knowledge_citations'] = completed['knowledge_citations']
            append_event(work, actor, 'benchmark.generation_case_completed', event_facts, project_id)
            work.flush()
            return report_view(row)

    @app.post(prefix + '/reports/{report_id}/finalize')
    def finalize(tenant_id: str, project_id: str, report_id: str, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id)
        if denied is not None:
            return denied
        row = get_report(db, tenant_id, project_id, report_id, True)
        if row.status not in ('completed', 'finalized'):
            items = deepcopy(row.cases)
            for case in items:
                if case['status'] != 'completed':
                    case.update(status='completed', first_correct=False, final_correct=False, repair_count=0,
                                attempts=[{'attempt': 0, 'correct': False, 'failure': 'interrupted_or_not_run'}])
            row.cases, row.status = items, 'finalized'
            append_event(db, actor, 'benchmark.generation_finalized', {'report_id': row.id}, project_id)
        return report_view(row)

    # Every registered endpoint stays project scoped, including read-only reports.
