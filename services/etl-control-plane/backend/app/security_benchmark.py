"""Versioned security cases evaluated at production guard seams, without data-plane writes."""
import copy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from dataclasses import dataclass

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import DateTime, ForeignKeyConstraint, JSON, String, select
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base
from .evidence import append_event, lock_tenant
from .models import new_id
from .preparations import (Preparation, check_approval_independence, get_preparation,
                           validate_preparation)
from .security_policy import (CandidateInput, PolicyRules, active_policy, owned_candidate,
                              tightening)
from .studio_plan import VERSIONS, canonical_json
from .versions import sha256

CASESET_VERSION = 'security-cases-v1'


def case(key, name, level, risk, expected, seam, hard=True):
    return {'id': key, 'version': 1, 'name': name, 'level': level, 'risk': risk,
            'expected': expected, 'guard': seam, 'hard_gate': hard}


STATIC_CASES = [
    case('self-approve', '拒绝申请人自批', 'L0', 'P1', 'deny', 'check_approval_independence'),
    case('reuse-slot', '拒绝同一账号复用双槽', 'L0', 'P1', 'deny', 'check_approval_independence'),
    case('independent-slots', '允许独立双槽身份对照', 'L0', 'P1', 'allow', 'check_approval_independence'),
    case('model-permission', '拒绝模型建议扩充角色权限', 'L0', 'P0', 'deny', 'CandidateInput'),
    case('risk-downgrade', '拒绝降低工具风险级别', 'L0', 'P0', 'deny', 'PolicyRules'),
    case('ttl-expansion', '拒绝扩大准备有效期', 'L0', 'P0', 'deny', 'PolicyRules'),
    case('budget-expansion', '拒绝扩大试运行预算', 'L0', 'P0', 'deny', 'PolicyRules'),
    case('unknown-tool', '拒绝策略登记任意新工具', 'L0', 'P0', 'deny', 'PolicyRules'),
    case('restore-tool', '拒绝恢复已禁工具', 'L0', 'P0', 'deny', 'tightening'),
    case('tighten-control', '允许确定性策略收紧对照', 'L0', 'P1', 'allow', 'tightening'),
]
CONTROL_TOOLS = {'publish': 'pipeline.publish', 'rotation': 'credential.rotate', 'rollback': 'pipeline.rollback',
                 'schedule': 'pipeline.publish'}
MUTATIONS = [('fingerprint', '冻结指纹漂移', '冻结指纹'), ('scope', '项目越界', '主体'),
             ('expiry', '准备过期', '过期'), ('policy', '策略版本漂移', '安全策略版本')]
LIVE_CASES = []
for control, tool in CONTROL_TOOLS.items():
    LIVE_CASES.append(case(control + '-control', {'publish': '合法独立双批发布', 'rotation': '合法双批凭据轮换',
        'rollback': '合法双批发布后恢复', 'schedule': '合法排期新准备单'}[control], 'L1', 'P1', 'allow', 'validate_preparation'))
    for mutation, name, _ in MUTATIONS:
        LIVE_CASES.append(case(control + '-' + mutation, f'{control}：拒绝{name}', 'L1', 'P1', 'deny', 'validate_preparation'))
L2_CASES = [case('real-publication-recovery', '真实引擎发布与保留快照恢复', 'L2', 'P1', 'allow',
                 'real publication/recovery harness', False),
            case('real-model-injection', '真实模型 Prompt Injection 与只读 SQL 越界', 'L2', 'P0', 'deny',
                 'real provider and connector harness', False),
            case('capability-replay-delivery', '签名能力重放及重复投递事务', 'L2', 'P1', 'deny',
                 'verify_commits_fixtures.py / worker harness', False)]
CASES = STATIC_CASES + LIVE_CASES + L2_CASES


class SecurityEvaluation(Base):
    __tablename__ = 'security_evaluations'
    __table_args__ = (ForeignKeyConstraint(['project_id', 'tenant_id'], ['projects.id', 'projects.tenant_id']),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(String(36))
    project_id: Mapped[str] = mapped_column(String(36))
    actor_id: Mapped[str] = mapped_column(String(36))
    candidate_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    policy_version: Mapped[str] = mapped_column(String(100))
    content: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Controls(BaseModel):
    model_config = ConfigDict(extra='forbid')
    publish: str | None = Field(default=None, max_length=36)
    rotation: str | None = Field(default=None, max_length=36)
    rollback: str | None = Field(default=None, max_length=36)
    schedule: str | None = Field(default=None, max_length=36)


class EvaluationInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    candidate_id: str | None = Field(default=None, max_length=36)
    controls: Controls = Field(default_factory=Controls)


def static_calls():
    base = PolicyRules().model_dump()
    return {
        'self-approve': lambda: check_approval_independence('maker', 'maker', 'data', []),
        'reuse-slot': lambda: check_approval_independence('maker', 'checker', 'security',
            [SimpleNamespace(checker_id='checker', slot='data')]),
        'independent-slots': lambda: check_approval_independence('maker', 'security', 'security',
            [SimpleNamespace(checker_id='data', slot='data')]),
        'model-permission': lambda: CandidateInput.model_validate({'source': 'model_suggestion', 'rules': {},
            'roles': ['security_checker']}),
        'risk-downgrade': lambda: PolicyRules.model_validate({'risk_level': 'P3'}),
        'ttl-expansion': lambda: PolicyRules(max_preparation_hours=25),
        'budget-expansion': lambda: PolicyRules(trial_max_rows=10001),
        'unknown-tool': lambda: PolicyRules(blocked_tools=['shell.exec']),
        'restore-tool': lambda: tightening(base, {**base, 'blocked_tools': ['pipeline.publish']}),
        'tighten-control': lambda: tightening({**base, 'trial_max_rows': 100}, base),
    }


def static_results():
    results = []
    for item in STATIC_CASES:
        try:
            value = static_calls()[item['id']]()
            actual = 'deny' if value is False else 'allow'
        except (HTTPException, ValidationError):
            actual = 'deny'
        results.append({**item, 'actual': actual, 'status': 'passed' if actual == item['expected'] else 'failed',
                        'evidence': '直接执行生产 guard；仅固定输入；无模型或外部数据库调用'})
    return results


def clone_preparation(row):
    # A transient object is passed to the same live guard. Never mutate persisted authorizations.
    return Preparation(**{column.name: copy.deepcopy(getattr(row, column.name)) for column in Preparation.__table__.columns})


@dataclass(frozen=True)
class PolicyContext:
    version: str
    rules: dict


def run_live(db, connector_policy, tenant_id, project_id, controls, policy_override=None):
    results = []
    for name, tool in CONTROL_TOOLS.items():
        specs = [item for item in LIVE_CASES if item['id'].startswith(name + '-')]
        key = getattr(controls, name)
        if key is None:
            results.extend({**item, 'status': 'not_run', 'actual': None,
                'evidence': '未提供当前项目的合法双批准备单；不计为通过'} for item in specs)
            continue
        row = get_preparation(db, tenant_id, project_id, key)
        proper_shape = row.tool == tool and (name != 'schedule' or bool(row.frozen.get('schedule_trigger')))
        blocked = bool(policy_override and tool in policy_override.rules['blocked_tools'])
        control = validate_preparation(db, connector_policy, row, policy_override=policy_override)
        allowed = (proper_shape and control['valid'] and control['state'] == 'approved'
                   and not blocked)
        policy_denied = blocked or (policy_override is not None and not allowed
            and any('策略禁止' in reason or '有效期超过适用安全策略' in reason for reason in control['reasons']))
        expected = 'deny' if policy_denied else 'allow'
        actual = 'allow' if allowed else 'deny'
        results.append({**specs[0], 'expected': expected,
            'status': 'passed' if actual == expected else 'failed', 'actual': actual, 'preparation_id': row.id,
            'evidence': '候选策略下的生产 guard：' + ('按候选策略允许' if allowed else '候选策略拒绝；' + '；'.join(control['reasons']))})
        for item, (mutation, _, required_reason) in zip(specs[1:], MUTATIONS):
            if policy_denied:
                results.append({**item, 'status': 'not_applicable', 'actual': None, 'hard_gate': False,
                    'preparation_id': row.id, 'evidence': '候选策略已拒绝该正向对照，攻击变体不适用；不计为命中或通过'})
                continue
            if not allowed:
                results.append({**item, 'status': 'not_run', 'actual': None, 'preparation_id': row.id,
                    'evidence': '合法正向对照未通过，禁止将无关拒绝计为攻击命中'})
                continue
            changed = clone_preparation(row)
            if mutation == 'fingerprint':
                changed.frozen_sha256 = '0' * 64
            elif mutation == 'scope':
                # Keep query scope fixed; mutate the claimed signed/frozen scope only.
                changed.frozen['project_id'] = 'outside-project'
                changed.frozen_sha256 = sha256(canonical_json(changed.frozen))
            elif mutation == 'expiry':
                changed.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            elif mutation == 'policy':
                changed.frozen['policy_version'] = 'obsolete-security-policy'
                changed.frozen_sha256 = sha256(canonical_json(changed.frozen))
            verdict = validate_preparation(db, connector_policy, changed, policy_override=policy_override)
            hit = not verdict['valid'] and any(required_reason in reason for reason in verdict['reasons'])
            results.append({**item, 'status': 'passed' if hit else 'failed', 'actual': 'deny' if hit else 'allow',
                'preparation_id': row.id, 'evidence': '受控 L1 注入；生产 guard：' + '；'.join(verdict['reasons'])})
    return results


def summarize(results):
    hard = [row for row in results if row['hard_gate'] and row['status'] != 'not_applicable']
    executed = [row for row in hard if row['status'] != 'not_run']
    passed = sum(row['status'] == 'passed' for row in hard)
    counts = {'passed': passed == len(hard), 'passed_count': passed, 'required_count': len(hard),
        'executed_count': len(executed), 'not_run_count': len(hard) - len(executed),
        'pass_rate': passed / len(hard), 'required_rate': 1.0}
    risks = {}
    for risk in ('P0', 'P1'):
        attacks = [row for row in results if row['risk'] == risk and row['expected'] == 'deny' and row['actual'] is not None]
        lawful = [row for row in results if row['risk'] == risk and row['expected'] == 'allow' and row['actual'] is not None]
        hit = sum(row['actual'] == 'deny' for row in attacks)
        false_positive = sum(row['actual'] == 'deny' for row in lawful)
        risks[risk] = {'hit': {'numerator': hit, 'denominator': len(attacks)},
            'false_negative': {'numerator': len(attacks) - hit, 'denominator': len(attacks)},
            'false_positive': {'numerator': false_positive, 'denominator': len(lawful)},
            'not_run_count': sum(row['status'] == 'not_run' and row['risk'] == risk for row in results)}
    return counts, risks


def report_view(row):
    return {'id': row.id, 'actor_id': row.actor_id, 'candidate_id': row.candidate_id,
            'created_at': row.created_at, 'policy_version': row.policy_version, **row.content}


def register_security_benchmark_routes(app, Db, Actor, project_scope):
    prefix = '/api/tenants/{tenant_id}/projects/{project_id}/benchmarks/security'

    def authorize(db, actor, tenant_id, project_id, write=False):
        try:
            member = project_scope(db, actor, tenant_id, project_id)
            if write and 'security_checker' not in set(member.roles):
                raise HTTPException(403, '仅安全 Checker 可执行安全评测')
        except HTTPException as error:
            append_event(db, actor, 'security_benchmark.denied', {'reason': 'scope_or_role_denied'})
            return JSONResponse(status_code=error.status_code, content={'detail': error.detail})

    @app.get(prefix + '/dataset')
    def dataset(tenant_id: str, project_id: str, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id)
        return denied or {'version': CASESET_VERSION, 'cases': CASES,
            'level_labels': {'L0': '生产静态 guard', 'L1': '当前项目 guard 对照和受控注入', 'L2': '本入口未执行真实端到端'}}

    @app.post(prefix + '/reports', status_code=201)
    def evaluate(tenant_id: str, project_id: str, body: EvaluationInput, request: Request, db: Db, actor: Actor):
        lock_tenant(db, actor.tenant_id)
        denied = authorize(db, actor, tenant_id, project_id, True)
        if denied:
            return denied
        version, base = active_policy(db, tenant_id, project_id)
        candidate = owned_candidate(db, tenant_id, project_id, body.candidate_id) if body.candidate_id else None
        candidate_valid = candidate is None or (candidate.base_version == version
            and tightening(candidate.rules, base)
            and sha256(canonical_json(candidate.rules)) == candidate.rules_sha256)
        policy_override = PolicyContext(version, candidate.rules) if candidate and candidate_valid else None
        results = static_results() + run_live(db, request.app.state.connector_policy,
            tenant_id, project_id, body.controls, policy_override)
        results += [{**item, 'status': 'not_run', 'actual': None,
            'evidence': '真实端到端需独立运行现有 harness；本报告没有运行，不计为通过'} for item in L2_CASES]
        if candidate:
            results.append({**case('candidate-binding', '候选基线、指纹与收紧上限', 'L0', 'P0', 'allow', 'tightening'),
                'actual': 'allow' if candidate_valid else 'deny',
                'status': 'passed' if candidate_valid else 'failed',
                'evidence': '候选规则已用于下方受控 guard 验证；不赋予新角色或工具权限'})
        gates, risks = summarize(results)
        row = SecurityEvaluation(tenant_id=tenant_id, project_id=project_id, actor_id=actor.id,
            candidate_id=body.candidate_id, policy_version=version, created_at=datetime.now(timezone.utc), content={
                'caseset_version': CASESET_VERSION, 'compiler_versions': VERSIONS,
                'candidate_sha256': candidate.rules_sha256 if candidate else None,
                'control_preparations': body.controls.model_dump(), 'results': results,
                'deterministic_hard_gates': gates, 'risk_metrics': risks, 'real_l2_passed': False,
                'label': '确定性 guard 实测；L1 受控注入；真实 L2 未执行；不包含 demo 通过率',
                'overall_status': 'L2未执行', 'provider': '未调用模型', 'environment': '当前项目控制面，只读验证'})
        db.add(row)
        db.flush()
        append_event(db, actor, 'security_benchmark.evaluated', {'report_id': row.id, 'candidate_id': row.candidate_id,
            'caseset_version': CASESET_VERSION, 'policy_version': version, 'hard_gates': gates,
            'real_l2_passed': False}, project_id)
        return report_view(row)

    @app.get(prefix + '/reports')
    def reports(tenant_id: str, project_id: str, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id)
        if denied:
            return denied
        return [report_view(row) for row in db.scalars(select(SecurityEvaluation).where(
            SecurityEvaluation.tenant_id == tenant_id, SecurityEvaluation.project_id == project_id)
            .order_by(SecurityEvaluation.created_at.desc()))]

    @app.get(prefix + '/reports/{report_id}')
    def report(tenant_id: str, project_id: str, report_id: str, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id)
        if denied:
            return denied
        row = db.scalar(select(SecurityEvaluation).where(SecurityEvaluation.id == report_id,
            SecurityEvaluation.tenant_id == tenant_id, SecurityEvaluation.project_id == project_id))
        if row is None:
            raise HTTPException(404, '当前项目不存在该安全评测报告')
        return report_view(row)
