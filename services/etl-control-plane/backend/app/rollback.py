"""Independent P1 rollback, one durable swap reservation and read-only recovery.

TargetOwnership serializes managed writers. The adapter must also own the external
DDL route: PostgreSQL cannot fence a separate Doris administrator. A retained
object is never dropped, recreated or merged with post-publication writes.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import os

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import DateTime, JSON, String, func, select
from sqlalchemy.orm import Mapped, mapped_column

from .command_signing import COMMAND_FORMAT, verify_envelope
from .connector_policy import ResourcePolicy, fingerprint
from .db import Base, Session
from .evidence import append_event, lock_tenant
from .execution import ExecutionRun, ManagedCommand, authorization_bindings
from .execution_runtime import EngineAttempt, TargetOwnership, record
from .models import new_id
from .preparations import (SLOTS, Preparation, current_role, decisions_for,
                           get_preparation, preparation_view, require_current_role)
from .publication import PublicationIntent, PublishedSnapshot, _moved, _object, _sha
from .run_control import RunControl
from .security_policy import active_policy, policy_reasons
from .studio_plan import VERSIONS
from .writer_credentials import resolve_execution_writer

TOOL = 'pipeline.rollback'
ROLLBACK_VERSION = 'publication-rollback-v1'


class RollbackIntent(Base):
    __tablename__ = 'rollback_intents'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    command_id: Mapped[str] = mapped_column(String(36), unique=True)
    run_id: Mapped[str] = mapped_column(String(36), unique=True)
    snapshot_id: Mapped[str] = mapped_column(String(36), unique=True)
    target_key: Mapped[str] = mapped_column(String(64), index=True)
    inputs: Mapped[dict] = mapped_column(JSON)
    input_sha256: Mapped[str] = mapped_column(String(64))
    phase: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str | None] = mapped_column(String(96), nullable=True)
    observed: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


def _require(condition, reason):
    if not condition:
        raise HTTPException(409, reason)


def retained_contract(db, tenant_id, project_id, snapshot_id, now, command_id=None):
    """Current latest-only retention and control-state gate; no external I/O."""
    snapshot = db.get(PublishedSnapshot, snapshot_id, populate_existing=True)
    _require(snapshot is not None, '保留快照不存在')
    source_run = db.get(ExecutionRun, snapshot.run_id)
    _require(source_run is not None and (source_run.tenant_id, source_run.project_id) ==
             (tenant_id, project_id), '保留快照不属于当前项目')
    publication = db.get(PublicationIntent, snapshot.intent_id)
    _require(publication is not None and publication.phase == 'confirmed' and publication.run_id == source_run.id,
             '原发布尚未确认')
    latest = db.scalar(select(PublishedSnapshot.id).where(PublishedSnapshot.target_key == snapshot.target_key)
        .order_by(PublishedSnapshot.confirmed_at.desc(), PublishedSnapshot.id.desc()).limit(1))
    _require(latest == snapshot.id, '仅允许回退最近一次成功发布')
    _require(snapshot.confirmed_at <= now < snapshot.retain_until and
             snapshot.retain_until == snapshot.confirmed_at + timedelta(days=7), '快照已过七天保留边界或期限不符')
    previous = db.scalar(select(RollbackIntent).where(RollbackIntent.snapshot_id == snapshot.id))
    _require(previous is None or previous.command_id == command_id, '此快照已接受回退；请查询原回退运行')
    owner = db.get(TargetOwnership, snapshot.target_key, populate_existing=True)
    _require(owner is None or owner.command_id == command_id, '物理目标仍被运行占有，禁止回退')
    identities = snapshot.identities
    before, after, proof = identities['before'], identities['after'], identities.get('retention_proof')
    _require(proof is not None, '原发布缺少保留对象数据版本与静止证明，禁止推断回退安全')
    for side in ('stable', 'shadow'):
        _require(_object(proof[side]) == after[side] and proof[side].get('visible_versions') and
                 set(proof[side]['visible_versions']) == set(after[side]['partition_ids']),
                 '保留对象数据版本或身份不完整')
    _require(after == {'stable': _moved(before['shadow'], before['stable']['table']),
                       'shadow': _moved(before['stable'], before['shadow']['table'])}, '发布前后对象身份绑定不符')
    incremental = identities.get('incremental')
    if incremental:
        from .incremental import Watermark, state_view
        current = db.get(Watermark, incremental['key'], populate_existing=True)
        _require(state_view(current) == incremental['after'], '水位或规范源/维度状态已变化，禁止回退')
    command = db.get(ManagedCommand, publication.command_id)
    _require(command is not None, '原发布签名命令不存在')
    target = command.envelope['payload']['resources']['target']
    return {'version': ROLLBACK_VERSION, 'snapshot_id': snapshot.id,
        'snapshot_sha256': _sha(identities), 'source_run_id': source_run.id,
        'source_command_id': command.id, 'target_key': snapshot.target_key,
        'retain_until': snapshot.retain_until.isoformat(), 'before': deepcopy(proof),
        'after': {'stable': _moved(proof['shadow'], proof['stable']['table']),
                  'shadow': _moved(proof['stable'], proof['shadow']['table'])},
        'incremental': deepcopy(incremental), 'target': deepcopy(target)}


def validate_rollback_preparation(db, policy, row, require_approved=True, check_expiry=True, now=None, policy_override=None):
    now = now or datetime.now(timezone.utc)
    frozen, reasons = row.frozen, policy_reasons(db, row, policy_override or getattr(policy, 'policy_override', None))
    eligible = {'operator': current_role(db, row.tenant_id, row.project_id, row.maker_id, 'operator')}
    if not eligible['operator']: reasons.append('申请人当前 Operator 资格失效')
    if check_expiry and now >= row.expires_at: reasons.append('准备单已过期，请重新准备与双审批')
    if _sha(frozen) != row.frozen_sha256: reasons.append('准备单冻结指纹不一致')
    if (row.tool != TOOL or row.risk_level != 'P1' or frozen.get('compiler_versions') != VERSIONS):
        reasons.append('回退工具、P1风险或适用策略不一致')
    if (any(frozen.get(key) != getattr(row, key) for key in
            ('tenant_id', 'project_id', 'maker_id', 'version_id', 'tool', 'environment', 'risk_level'))
            or frozen.get('created_at') != row.created_at.isoformat() or frozen.get('expires_at') != row.expires_at.isoformat()):
        reasons.append('回退准备单主体、工具、版本或时间绑定不符')
    contract = frozen.get('rollback_contract', {})
    accepted = db.scalar(select(ManagedCommand.id).where(ManagedCommand.run_id.in_(
        select(ExecutionRun.id).where(ExecutionRun.preparation_id == row.id))))
    try:
        current = retained_contract(db, row.tenant_id, row.project_id, contract.get('snapshot_id'), now, accepted)
        _require(current == contract, '冻结快照、对象或控制状态已变化')
        _require(frozen['execution_facts']['target'] == current['target'] and
                 frozen['execution_sha256'] == _sha(current), '回退执行事实指纹不一致')
        resolve_execution_writer(db, policy, row.tenant_id, row.project_id, current['target'])
    except (HTTPException, ValueError) as error:
        reasons.append(error.detail if isinstance(error, HTTPException) else str(error))
    decisions = decisions_for(db, row)
    for decision in decisions:
        eligible[decision.slot] = decision.slot in SLOTS and current_role(
            db, row.tenant_id, row.project_id, decision.checker_id, SLOTS[decision.slot])
        if not eligible[decision.slot]: reasons.append('审批人当前具名职责失效')
        if decision.checker_id == row.maker_id or decision.frozen_sha256 != row.frozen_sha256:
            reasons.append('审批独立性或冻结指纹不一致')
    if len({d.checker_id for d in decisions}) != len(decisions): reasons.append('同一账号不可承担两个审批槽')
    if reasons:
        state = 'expired' if check_expiry and now >= row.expires_at else 'invalidated'
    elif any(d.decision == 'reject' for d in decisions):
        state = 'rejected'; reasons.append('已有具名拒绝，须重新准备')
    elif {d.slot for d in decisions if d.decision == 'approve'} == set(SLOTS):
        state = 'approved'
    else:
        state = 'pending'
        if require_approved: reasons.append('回退须另行独立数据与安全双审批')
    return {'valid': not reasons, 'reasons': reasons, 'state': state, 'current_eligibility': eligible}


def build_adapter(db, policy, secrets, contract):
    from .real_publication import DorisPublicationAdapter
    from .real_runtime import _manifest
    resource, reference = resolve_execution_writer(db, policy, db.get(ExecutionRun, contract['source_run_id']).tenant_id,
        db.get(ExecutionRun, contract['source_run_id']).project_id, contract['target'])
    attempt = db.get(EngineAttempt, contract['source_command_id'])
    _require(attempt is not None and attempt.request.get('adapter') == 'real', '原发布实际执行绑定不可确认')
    return DorisPublicationAdapter(resource, secrets.open(reference), attempt.request, _manifest(None))


def check_rollback_resources(db, policy, secrets, row, actor, role, adapter=None):
    require_current_role(db, row.tenant_id, row.project_id, actor.id, role)
    _require(actor.tenant_id == row.tenant_id, '无权检查其他租户的回退')
    validation = validate_rollback_preparation(db, policy, row, require_approved=False)
    _require(validation['valid'], '；'.join(validation['reasons']))
    contract = row.frozen['rollback_contract']
    adapter = adapter or build_adapter(db, policy, secrets, contract)
    try:
        observed = observe_retained(adapter, contract)
        _require(observed == contract['before'], '旧表或当前表已修改、缺失、仍有写入或身份不符，禁止回退')
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(409, '保留表数据版本、写入静止或观察权限不可确认，禁止回退') from None
    append_event(db, actor, 'rollback.resources_checked', {'snapshot_id': contract['snapshot_id'],
        'snapshot_sha256': contract['snapshot_sha256'], 'observed': observed, 'read_only': True},
        row.project_id, preparation_id=row.id)
    return adapter


def create_rollback_preparation(db, policy, secrets, actor, tenant_id, project_id, snapshot_id):
    lock_tenant(db, tenant_id)
    require_current_role(db, tenant_id, project_id, actor.id, 'operator')
    _require(actor.tenant_id == tenant_id, '无权回退其他租户的发布')
    now = db.scalar(select(func.clock_timestamp()))
    contract = retained_contract(db, tenant_id, project_id, snapshot_id, now)
    source = db.get(ExecutionRun, contract['source_run_id'])
    original = get_preparation(db, tenant_id, project_id, source.preparation_id)
    policy_version, rules = active_policy(db, tenant_id, project_id)
    _require(TOOL not in rules['blocked_tools'], '适用安全策略禁止回退工具')
    expires = min(now + timedelta(hours=rules['max_preparation_hours']), datetime.fromisoformat(contract['retain_until']))
    frozen = {'tenant_id': tenant_id, 'project_id': project_id, 'maker_id': actor.id,
        'version_id': original.version_id, 'tool': TOOL, 'environment': 'local', 'risk_level': 'P1',
        'risk_reason': '发布后回退须另行具名独立双审批', 'rollback_contract': contract,
        'policy_version': policy_version, 'compiler_versions': VERSIONS, 'approval_slots': list(SLOTS),
        'execution_sha256': _sha(contract), 'bundle_sha256': _sha({}), 'artifact_hashes': {},
        'execution_facts': {'source': {}, 'target': contract['target']},
        'authorized_operation': {'tool': TOOL, 'tools': [TOOL], 'data_plane_mutation': True},
        'budget': {'max_swaps': 1}, 'runtime_supervision_contract': None,
        'impact': '仅恢复最近发布前完整结果与对应水位、规范源和维度状态；不合并后续外部写入',
        'recovery': '外部结果未知时保留目标隔离，只读核对；不重放、不删除对象',
        'created_at': now.isoformat(), 'expires_at': expires.isoformat()}
    row = Preparation(id=new_id(), tenant_id=tenant_id, project_id=project_id, maker_id=actor.id,
        version_id=original.version_id, tool=TOOL, environment='local', risk_level='P1', frozen=frozen,
        frozen_sha256=_sha(frozen), created_at=now, expires_at=expires)
    db.add(row); db.flush()
    check_rollback_resources(db, policy, secrets, row, actor, 'operator')
    append_event(db, actor, 'rollback.prepared', {'snapshot_id': snapshot_id,
        'frozen_sha256': row.frozen_sha256, 'retain_until': contract['retain_until']}, project_id, preparation_id=row.id)
    return row


def accept_rollback(db, row, command, now):
    """Caller transaction atomically owns capability, run, Outbox and this fence."""
    contract = row.frozen['rollback_contract']
    _require(retained_contract(db, row.tenant_id, row.project_id, contract['snapshot_id'], now) == contract,
             '回退快照或目标锁已变化')
    stable = contract['before']['stable']
    db.add(TargetOwnership(target_key=contract['target_key'], command_id=command.id,
        identity={key: stable[key] for key in ('physical_cluster_id', 'database', 'table')}, acquired_at=now))
    db.add(RollbackIntent(command_id=command.id, run_id=command.run_id, snapshot_id=contract['snapshot_id'],
        target_key=contract['target_key'], inputs=contract, input_sha256=_sha(contract),
        phase='prepared', created_at=now, updated_at=now))
    db.flush()
    record(db, db.get(ExecutionRun, command.run_id), 'rollback.accepted', {'snapshot_id': contract['snapshot_id'],
        'target_key': contract['target_key'], 'input_sha256': _sha(contract)})


def observe_retained(adapter, contract):
    stable, shadow = contract['before']['stable'], contract['before']['shadow']
    return adapter.retention_proof(stable['physical_cluster_id'], stable['database'], stable['table'], shadow['table'])


class RollbackService:
    def __init__(self, sessions=Session, adapter=None, *, policy=None, secrets=None):
        self.sessions, self.adapter = sessions, adapter
        self.policy, self.secrets = policy, secrets

    def _intent(self, db, command_id):
        command = db.get(ManagedCommand, command_id)
        _require(command is not None, '回退命令不存在')
        lock_tenant(db, command.tenant_id)
        intent = db.scalar(select(RollbackIntent).where(RollbackIntent.command_id == command_id)
            .with_for_update().execution_options(populate_existing=True))
        _require(intent is not None and _sha(intent.inputs) == intent.input_sha256, '持久回退意图缺失或指纹不符')
        return command, intent

    def _gates(self, db, command, intent):
        run = db.get(ExecutionRun, command.run_id)
        row = get_preparation(db, command.tenant_id, command.project_id, run.preparation_id, lock=True)
        policy = self.policy if self.policy is not None else ResourcePolicy()
        validation = validate_rollback_preparation(db, policy, row, check_expiry=False)
        _require(validation['valid'], '；'.join(validation['reasons']))
        payload = verify_envelope(command.envelope, os.environ['COMMAND_PUBLIC_KEY'], COMMAND_FORMAT)
        expected = {'command_id': command.id, 'run_id': run.id, **authorization_bindings(row, run.subject)}
        _require(all(payload.get(key) == value for key, value in expected.items()) and
                 payload.get('rollback_contract') == intent.inputs and run.subject == row.maker_id,
                 '回退签名命令或申请人绑定不符')
        _require(current_role(db, command.tenant_id, command.project_id, run.subject, 'operator'), '当前 Operator 资格失效')
        owner = db.get(TargetOwnership, intent.target_key, populate_existing=True)
        _require(owner is not None and owner.command_id == command.id, '回退目标隔离锁缺失')
        return row

    def execute(self, command_id):
        with self.sessions.begin() as db:
            command, intent = self._intent(db, command_id)
            if intent.phase in ('confirmed', 'denied'): return rollback_view(db, command_id)
            if intent.phase != 'prepared':
                observe_only = True
            else:
                observe_only = False
                try:
                    self._gates(db, command, intent)
                except (HTTPException, ValueError):
                    # No mutation has been reserved: safely reject this command.
                    return self._deny(db, command, intent)
                intent.phase = 'dispatching'
                intent.updated_at = db.scalar(select(func.clock_timestamp()))
                record(db, db.get(ExecutionRun, intent.run_id), 'rollback.swap_reserved', {
                    'intent_id': intent.id, 'input_sha256': intent.input_sha256})
        if observe_only: return self.reconcile(command_id)
        # This transaction starts only after dispatching has committed durably.
        try:
            with self.sessions.begin() as db:
                command, intent = self._intent(db, command_id)
                self._gates(db, command, intent)
                from .managed_secrets import SecretProvider
                adapter = self.adapter or build_adapter(db,
                    self.policy if self.policy is not None else ResourcePolicy(), self.secrets or SecretProvider(), intent.inputs)
                _require(observe_retained(adapter, intent.inputs) == intent.inputs['before'], '回退前保留对象已变化')
                stable = intent.inputs['before']['stable']
                adapter.swap(stable['physical_cluster_id'], stable['database'], stable['table'], intent.inputs['before']['shadow']['table'])
        except Exception:
            with self.sessions.begin() as db:
                command, intent = self._intent(db, command_id)
                intent.phase, intent.reason = 'unknown', 'external_effect_unconfirmed'
                db.get(ExecutionRun, intent.run_id).status = 'rollback_unknown'
                record(db, db.get(ExecutionRun, intent.run_id), 'rollback.unknown', {'intent_id': intent.id})
                return rollback_view(db, command_id)
        return self.reconcile(command_id)

    def _deny(self, db, command, intent):
        intent.phase, intent.reason = 'denied', 'authorization_or_retention_changed_before_dispatch'
        owner = db.get(TargetOwnership, intent.target_key)
        if owner and owner.command_id == command.id: db.delete(owner)
        db.get(ExecutionRun, intent.run_id).status = 'denied'
        db.get(RunControl, command.id).wake_at = None
        record(db, db.get(ExecutionRun, intent.run_id), 'rollback.denied', {'intent_id': intent.id, 'reason': intent.reason})
        db.flush()
        return rollback_view(db, command.id)

    def reconcile(self, command_id):
        try:
            with self.sessions.begin() as db:
                command, intent = self._intent(db, command_id)
                if intent.phase not in ('dispatching', 'unknown'): return rollback_view(db, command_id)
                from .managed_secrets import SecretProvider
                adapter = self.adapter or build_adapter(db,
                    self.policy if self.policy is not None else ResourcePolicy(), self.secrets or SecretProvider(), intent.inputs)
                observed = observe_retained(adapter, intent.inputs)
        except Exception:
            observed = None
        with self.sessions.begin() as db:
            command, intent = self._intent(db, command_id)
            if intent.phase not in ('dispatching', 'unknown'): return rollback_view(db, command_id)
            now = db.scalar(select(func.clock_timestamp()))
            owner = db.get(TargetOwnership, intent.target_key, populate_existing=True)
            reason = 'object_or_write_state_unconfirmed'
            confirmed = observed == intent.inputs['after'] and owner is not None and owner.command_id == command.id
            if confirmed:
                # Prove every control binding before changing any state. On a
                # failed PG commit dispatching/unknown and ownership survive.
                incremental = intent.inputs.get('incremental')
                if incremental:
                    from .incremental import Watermark, restore_snapshot_state, state_view
                    state = db.get(Watermark, incremental['key'], with_for_update=True, populate_existing=True)
                    if state_view(state) != incremental['after']:
                        confirmed, reason = False, 'control_state_changed'
                    else:
                        restore_snapshot_state(db, incremental, now)
            run = db.get(ExecutionRun, intent.run_id)
            if confirmed:
                intent.phase, intent.reason, run.status = 'confirmed', None, 'rolled_back'
                control = db.get(RunControl, command.id)
                control.facts = {**control.facts, 'rollback': {'confirmed': True, 'snapshot_id': intent.snapshot_id,
                    'control_state_restored': True, 'cross_database_atomic': False}}
                control.wake_at = None
                db.delete(owner)
            else:
                intent.phase, intent.reason, run.status = 'unknown', reason, 'rollback_unknown'
                if observed == intent.inputs['before']: intent.reason = 'before_state_observed_no_replay'
            intent.observed, intent.updated_at = observed, now
            record(db, run, 'rollback.observed', {'intent_id': intent.id, 'phase': intent.phase,
                'reason': intent.reason, 'observed': observed, 'input_sha256': intent.input_sha256,
                'control_state_restored': confirmed, 'cross_database_atomic': False})
            db.flush()
            return rollback_view(db, command_id)


def rollback_view(db, command_id):
    intent = db.scalar(select(RollbackIntent).where(RollbackIntent.command_id == command_id))
    if intent is None: return None
    owner = db.get(TargetOwnership, intent.target_key)
    return {'intent_id': intent.id, 'command_id': command_id, 'run_id': intent.run_id, 'snapshot_id': intent.snapshot_id,
        'phase': intent.phase, 'reason': intent.reason, 'plan': intent.inputs, 'input_sha256': intent.input_sha256,
        'observed': intent.observed, 'updated_at': intent.updated_at,
        'ownership_retained': bool(owner and owner.command_id == command_id), 'cross_database_atomic': False}


def advance_rollback(command_id, sessions=Session):
    from .real_runtime import _command_lock
    with _command_lock(sessions, 'rollback:' + command_id) as acquired:
        if not acquired: return 'busy'
        try:
            result = RollbackService(sessions).execute(command_id)
            return 'rollback_' + result['phase']
        except Exception:
            # An interrupted dispatch is never submitted again. RunControl's
            # durable wake deadline keeps read-only recovery due after restarts.
            return 'rollback_pending'


def register_rollback_routes(app, Db, Actor, project_scope):
    prefix = '/api/tenants/{tenant_id}/projects/{project_id}/runs/{run_id}/rollback'

    @app.post(prefix + '/prepare', status_code=201)
    def prepare_rollback(tenant_id: str, project_id: str, run_id: str, request: Request, db: Db, actor: Actor):
        lock_tenant(db, actor.tenant_id)
        try:
            project_scope(db, actor, tenant_id, project_id)
            require_current_role(db, tenant_id, project_id, actor.id, 'operator')
            snapshot = db.scalar(select(PublishedSnapshot).where(PublishedSnapshot.run_id == run_id))
            _require(snapshot is not None, '此运行没有已确认发布快照')
            with db.begin_nested():
                row = create_rollback_preparation(db, request.app.state.connector_policy,
                    request.app.state.secret_provider, actor, tenant_id, project_id, snapshot.id)
            return preparation_view(db, request.app.state.connector_policy, row)
        except HTTPException as error:
            append_event(db, actor, 'rollback.prepare_denied', {'reason': error.detail}, project_id, run_id=run_id)
            return JSONResponse(status_code=error.status_code, content={'detail': error.detail})

    @app.post(prefix + '/reconcile', status_code=202)
    def reconcile_rollback(tenant_id: str, project_id: str, run_id: str, db: Db, actor: Actor):
        from .execution import get_run
        lock_tenant(db, actor.tenant_id)
        project_scope(db, actor, tenant_id, project_id)
        require_current_role(db, tenant_id, project_id, actor.id, 'operator')
        run = get_run(db, tenant_id, project_id, run_id)
        command = db.scalar(select(ManagedCommand).where(ManagedCommand.run_id == run.id))
        intent = db.scalar(select(RollbackIntent).where(RollbackIntent.command_id == command.id))
        _require(intent is not None and intent.phase in ('dispatching', 'unknown'), '仅已预约回退可只读核对')
        db.get(RunControl, command.id).wake_at = db.scalar(select(func.clock_timestamp()))
        append_event(db, actor, 'rollback.reconciliation_requested', {'intent_id': intent.id, 'read_only': True}, project_id, run_id=run.id)
        return {'intent_id': intent.id, 'phase': intent.phase, 'read_only': True}
