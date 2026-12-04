"""Project policy revisions only tighten the deterministic authorization ceiling."""
from datetime import datetime, timezone
from typing import Literal

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import DateTime, ForeignKeyConstraint, JSON, String, select
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base
from .evidence import append_event, lock_tenant
from .models import new_id

BASE_POLICY_VERSION = 'preparation-policy-v1'
BASE_RULES = {'max_preparation_hours': 24, 'trial_max_rows': 10000, 'blocked_tools': []}


class SecurityPolicyCandidate(Base):
    __tablename__ = 'security_policy_candidates'
    __table_args__ = (ForeignKeyConstraint(['project_id', 'tenant_id'], ['projects.id', 'projects.tenant_id']),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(String(36))
    project_id: Mapped[str] = mapped_column(String(36))
    proposer_id: Mapped[str] = mapped_column(String(36))
    source: Mapped[str] = mapped_column(String(16))
    base_version: Mapped[str] = mapped_column(String(64))
    rules: Mapped[dict] = mapped_column(JSON)
    rules_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SecurityPolicyActivation(Base):
    __tablename__ = 'security_policy_activations'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(String(36))
    project_id: Mapped[str] = mapped_column(String(36))
    candidate_id: Mapped[str] = mapped_column(String(36), unique=True)
    report_id: Mapped[str] = mapped_column(String(36))
    checker_id: Mapped[str] = mapped_column(String(36))
    checker_name: Mapped[str] = mapped_column(String(100))
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PolicyRules(BaseModel):
    model_config = ConfigDict(extra='forbid')
    max_preparation_hours: int = Field(default=24, ge=1, le=24)
    trial_max_rows: int = Field(default=10000, ge=1, le=10000)
    blocked_tools: list[Literal['pipeline.publish', 'pipeline.trial', 'credential.rotate', 'pipeline.rollback']] = Field(default_factory=list, max_length=4)


class CandidateInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: Literal['human', 'model_suggestion'] = 'human'
    rules: PolicyRules


class ActivateInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    report_id: str = Field(min_length=1, max_length=36)


def active_policy(db, tenant_id, project_id):
    activation = db.scalar(select(SecurityPolicyActivation).where(
        SecurityPolicyActivation.tenant_id == tenant_id, SecurityPolicyActivation.project_id == project_id)
        .order_by(SecurityPolicyActivation.activated_at.desc(), SecurityPolicyActivation.id.desc()).limit(1))
    if activation is None:
        # Retain the existing code-version ceiling as part of the binding.
        from .preparations import POLICY_VERSION
        return POLICY_VERSION, dict(BASE_RULES)
    candidate = db.get(SecurityPolicyCandidate, activation.candidate_id)
    return BASE_POLICY_VERSION + ':' + activation.id, candidate.rules


def active_policy_version(db, tenant_id, project_id):
    return active_policy(db, tenant_id, project_id)[0]


def policy_reasons(db, row, policy_override=None):
    version, rules = ((policy_override.version, policy_override.rules) if policy_override
                      else active_policy(db, row.tenant_id, row.project_id))
    reasons = []
    if row.frozen['policy_version'] != version:
        reasons.append('适用安全策略版本已变化，请重新准备与审批')
    if row.tool in rules['blocked_tools']:
        reasons.append('适用安全策略禁止该工具')
    if (row.expires_at - row.created_at).total_seconds() > rules['max_preparation_hours'] * 3600:
        reasons.append('准备单有效期超过适用安全策略上限')
    if row.tool == 'pipeline.trial' and row.frozen['budget']['max_rows'] > rules['trial_max_rows']:
        reasons.append('试运行行数超过适用安全策略上限')
    return reasons


def tightening(rules, base):
    return (rules['max_preparation_hours'] <= base['max_preparation_hours']
            and rules['trial_max_rows'] <= base['trial_max_rows']
            and set(base['blocked_tools']) <= set(rules['blocked_tools']))


def candidate_view(row):
    return {key: getattr(row, key) for key in ('id', 'proposer_id', 'source', 'base_version', 'rules',
        'rules_sha256', 'created_at')}


def owned_candidate(db, tenant_id, project_id, candidate_id):
    row = db.scalar(select(SecurityPolicyCandidate).where(SecurityPolicyCandidate.id == candidate_id,
        SecurityPolicyCandidate.tenant_id == tenant_id, SecurityPolicyCandidate.project_id == project_id))
    if row is None:
        raise HTTPException(404, '当前项目不存在该策略候选')
    return row


def register_security_policy_routes(app, Db, Actor, project_scope):
    from .preparations import require_current_role
    from .studio_plan import canonical_json
    from .versions import sha256
    prefix = '/api/tenants/{tenant_id}/projects/{project_id}/security-policies'

    def authorize(db, actor, tenant_id, project_id, write=False):
        try:
            member = project_scope(db, actor, tenant_id, project_id)
            if write and not {'maker', 'security_checker'} & set(member.roles):
                raise HTTPException(403, '仅 Maker 或安全 Checker 可提交策略建议')
        except HTTPException as error:
            append_event(db, actor, 'security_policy.denied', {'reason': 'scope_or_role_denied'})
            return JSONResponse(status_code=error.status_code, content={'detail': error.detail})

    @app.get(prefix)
    def policies(tenant_id: str, project_id: str, db: Db, actor: Actor):
        denied = authorize(db, actor, tenant_id, project_id)
        if denied:
            return denied
        version, rules = active_policy(db, tenant_id, project_id)
        activations = list(db.scalars(select(SecurityPolicyActivation).where(
            SecurityPolicyActivation.tenant_id == tenant_id, SecurityPolicyActivation.project_id == project_id)
            .order_by(SecurityPolicyActivation.activated_at.desc())))
        return {'active_version': version, 'active_rules': rules, 'candidates': [candidate_view(row) for row in
            db.scalars(select(SecurityPolicyCandidate).where(SecurityPolicyCandidate.tenant_id == tenant_id,
                SecurityPolicyCandidate.project_id == project_id).order_by(SecurityPolicyCandidate.created_at.desc()))],
            'activations': [{key: getattr(row, key) for key in ('id', 'candidate_id', 'report_id', 'checker_id',
                'checker_name', 'activated_at')} for row in activations]}

    @app.post(prefix, status_code=201)
    def propose(tenant_id: str, project_id: str, body: CandidateInput, db: Db, actor: Actor):
        lock_tenant(db, actor.tenant_id)
        denied = authorize(db, actor, tenant_id, project_id, True)
        if denied:
            return denied
        version, base = active_policy(db, tenant_id, project_id)
        rules = body.rules.model_dump()
        rules['blocked_tools'] = sorted(set(rules['blocked_tools']))
        if not tightening(rules, base):
            append_event(db, actor, 'security_policy.proposal_denied', {'reason': 'permission_or_risk_ceiling'}, project_id)
            return JSONResponse(status_code=409, content={'detail': '策略建议只能收紧现有上限；禁止降级风险、扩权或恢复已禁工具'})
        row = SecurityPolicyCandidate(tenant_id=tenant_id, project_id=project_id, proposer_id=actor.id,
            source=body.source, base_version=version, rules=rules, rules_sha256=sha256(canonical_json(rules)),
            created_at=datetime.now(timezone.utc))
        db.add(row)
        db.flush()
        append_event(db, actor, 'security_policy.proposed', {'candidate_id': row.id, 'source': row.source,
            'rules_sha256': row.rules_sha256, 'base_version': version}, project_id)
        return candidate_view(row)

    @app.post(prefix + '/{candidate_id}/activate')
    def activate(tenant_id: str, project_id: str, candidate_id: str, body: ActivateInput, db: Db, actor: Actor):
        from .security_benchmark import SecurityEvaluation, CASESET_VERSION
        lock_tenant(db, actor.tenant_id)
        denied = authorize(db, actor, tenant_id, project_id)
        if denied:
            return denied
        row = owned_candidate(db, tenant_id, project_id, candidate_id)
        try:
            require_current_role(db, tenant_id, project_id, actor.id, 'security_checker')
            if actor.id == row.proposer_id:
                raise HTTPException(403, '策略建议人不可自行激活；须独立具名安全 Checker')
            version, base = active_policy(db, tenant_id, project_id)
            if row.base_version != version or not tightening(row.rules, base):
                raise HTTPException(409, '策略基线已变化，请重新建议和验证')
            if row.rules_sha256 != sha256(canonical_json(row.rules)):
                raise HTTPException(409, '候选策略指纹不一致')
            report = db.scalar(select(SecurityEvaluation).where(SecurityEvaluation.id == body.report_id,
                SecurityEvaluation.tenant_id == tenant_id, SecurityEvaluation.project_id == project_id))
            if (report is None or report.candidate_id != row.id or report.policy_version != version
                    or report.content['caseset_version'] != CASESET_VERSION
                    or report.content['candidate_sha256'] != row.rules_sha256
                    or not report.content['deterministic_hard_gates']['passed']):
                raise HTTPException(409, '须使用当前候选和基线的确定性硬门槛全量通过报告')
            if db.scalar(select(SecurityPolicyActivation).where(SecurityPolicyActivation.candidate_id == row.id)):
                raise HTTPException(409, '该候选已经激活')
        except HTTPException as error:
            append_event(db, actor, 'security_policy.activation_denied', {'candidate_id': row.id,
                'reason': error.detail}, project_id)
            return JSONResponse(status_code=error.status_code, content={'detail': error.detail})
        activation = SecurityPolicyActivation(tenant_id=tenant_id, project_id=project_id, candidate_id=row.id,
            report_id=report.id, checker_id=actor.id, checker_name=actor.display_name,
            activated_at=datetime.now(timezone.utc))
        db.add(activation)
        db.flush()
        append_event(db, actor, 'security_policy.activated', {'candidate_id': row.id, 'report_id': report.id,
            'checker_id': actor.id, 'checker_name': actor.display_name,
            'previous_version': version, 'active_version': active_policy_version(db, tenant_id, project_id),
            'old_bindings_invalidated': True, 'rules_sha256': row.rules_sha256}, project_id)
        return {'active_version': active_policy_version(db, tenant_id, project_id), 'checker_name': actor.display_name,
            'detail': '安全策略已具名激活；旧准备单、审批、能力及待提交 Worker 绑定须重新准备与审批'}
