"""Isolated historical data-plane authority; task payloads contain parent IDs only.

The independently deployed worker owns the cursor and Stream Load traffic. PG
stores immutable descriptors, hashes and original receipts, never business rows.
A committed creation/run claim is never taken over after process loss.
"""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import math
import ipaddress
import json
import os
import re
from pathlib import Path
from uuid import uuid4

import pymysql
from sqlalchemy import func, select

from .connector_policy import ResourcePolicy, fingerprint
from .connector_probe import identifier
from .db import Session
from .doris_objects import DorisObjects, object_marker
from .doris_transport import DorisStreamTransport
from .evidence import lock_tenant
from .execution import ExecutionRun, ManagedCommand
from .execution_runtime import EngineAttempt, TargetOwnership
from .history_contract import (HistoryColumn, HistoryStreamDescriptor, HistorySupervisionInput,
                                normalize_history_value)
from .incremental_history import HistoryBuild, merge_select
from .managed_load import FrozenLoadBinding, LoadBatch, LoadRun, ManagedLoad
from .managed_secrets import SecretProvider
from .models import new_id
from .preparations import Preparation
from .quality_runtime import QualityRun
from .real_engine import shadow_table
from .real_resources import RealResourceResolver
from .real_runtime import _authorized, _gate, _identity_valid, _manifest, _original, _require, _sha
from .run_control import RunControl
from .studio_plan import column_type
from .supervision_runtime import RuntimeSupervision


HISTORY_VERSION = 'history-worker-v1'


def _json(value):
    return json.loads(json.dumps(value, default=lambda item: item.isoformat(), sort_keys=True))


def _history_manifest(value=None):
    if value is not None:
        return deepcopy(value)
    path = os.environ.get('HISTORY_DEPLOYMENT_FILE')
    _require(bool(path), 'history_deployment_missing')
    raw = Path(path).read_bytes()
    _require(0 < len(raw) <= 1048576, 'history_deployment_invalid')
    return json.loads(raw)


def _history_gate(inputs, resource, deployment, verifier=None):
    _require(deployment.get('format') == 'history-worker-deployment/v1'
        and deployment.get('parent_manifest_sha256') == inputs['parent_manifest_sha256'],
        'history_deployment_parent_mismatch')
    entry = deployment.get('resources', {}).get(inputs['target_resource_id'], {})
    _require(entry.get('resource_fingerprint') == inputs['target_resource_fingerprint']
        and entry.get('writer_resource_fingerprint') == fingerprint(resource)
        and entry.get('physical_cluster_id') == resource['physical_cluster_id']
        and entry.get('database') == resource['database']
        and entry.get('worker_role') == 'history' and entry.get('queue') == 'managed_history',
        'history_deployment_scope_mismatch')
    for key in ('backend_route', 'sql_route'):
        route = entry.get(key, {})
        _require(isinstance(route.get('host'), str) and type(route.get('port')) is int
            and 0 < route['port'] <= 65535, 'history_route_invalid')
        ipaddress.ip_address(route['host'])
    _require(entry['sql_route']['port'] == resource['port'], 'history_sql_scope_mismatch')
    if verifier is None:
        path = os.environ.get('HISTORY_NETWORK_RECEIPT_FILE')
        _require(bool(path), 'history_network_receipt_missing')
        raw = Path(path).read_bytes()
        _require(0 < len(raw) <= 1048576
            and hashlib.sha256(raw).hexdigest() == entry.get('network_receipt_sha256'),
            'history_network_receipt_mismatch')
        from .history_network import verify_history_network
        _require(verify_history_network(entry, raw) is True, 'history_network_unqualified')
    else:
        _require(verifier(entry) is True, 'history_network_unqualified')
    return deepcopy(entry)


def _load_binding(inputs, route):
    identity = route['object_identity']
    return FrozenLoadBinding(command_id=inputs['load_handle'], run_id=inputs['run_id'],
        engine_job_id=inputs['engine_job_id'], command_sha256=inputs['command_sha256'],
        contract_sha256=_sha(inputs['budget']), physical_cluster_id=identity['physical_cluster_id'],
        database=identity['database'], table=identity['table'], object_id=fingerprint(identity),
        writer_reference_id=route['writer_secret_reference_id'], writer_version=route['writer_secret_version'],
        backend_ids=(route['backend_route']['backend_id'],), quality_contract_sha256=inputs['quality_sha256'])


def _proof(row):
    return {'phase': row.phase, 'reason': row.reason, 'result': deepcopy(row.result)}


def prepare_history(command_id, *, sessions=Session, policy=None, secrets=None, manifest=None,
                    network_verifier=None):
    """Freeze a durable queue intent after original final delta/quality proof.

    No history deployment or object is trusted here. The isolated worker qualifies
    its own deployment before reserving CREATE and every later external operation.
    """
    with sessions() as db:
        _require(db.get(ManagedCommand, command_id) is not None, 'real_command_missing')
    policy, secrets = policy or ResourcePolicy(), secrets or SecretProvider()
    with sessions.begin() as db:
        # Resolve the signed parent before reading even a deployment file.
        command, run, prep, payload, _, _ = _authorized(db, command_id, policy, secrets)
        existing = db.get(HistoryBuild, command_id)
        if existing is not None:
            _require(existing.inputs.get('version') == HISTORY_VERSION
                and existing.inputs.get('command_sha256') == _sha(command.envelope)
                and existing.inputs.get('request_sha256') == db.get(EngineAttempt, command_id).request_sha256,
                'history_originals_changed')
            return _proof(existing)
    deployment = _manifest(manifest)
    resolver = RealResourceResolver(sessions=sessions, policy=policy, secrets=secrets, manifest=deployment)
    from .real_finalization import _current
    with sessions.begin() as db:
        command, run, _, control, quality, original, _, resource, _ = _current(
            db, command_id, policy, secrets, deployment, network_verifier, resolver)
        prep = db.get(Preparation, run.preparation_id)
        contract = payload.get('incremental_contract')
        _require(contract is not None and contract == prep.frozen['execution_facts'].get('incremental_contract')
            and prep.tool == 'pipeline.publish' and prep.risk_level == 'P1', 'history_incremental_publish_required')
        _require(quality.finalized and quality.report and quality.report.get('publication_veto') is False,
            'history_delta_quality_missing')
        stable = prep.frozen.get('publication_contract', {}).get('stable_identity')
        _require(stable is not None, 'history_stable_identity_missing')
        object_run, build_id, load_handle = run.id + '-history', new_id(), new_id()
        columns = prep.frozen['execution_facts']['target']['schema']['columns']
        specification = {'target_table': stable['table'], 'object_run_id': object_run,
            'object_command_id': command.id, 'physical_cluster_id': resource['physical_cluster_id'],
            'database': resource['database'], 'table': shadow_table(stable['table'], object_run),
            'marker': object_marker(command.id), 'schema': columns}
        inputs = {'version': HISTORY_VERSION, 'build_id': build_id, 'load_handle': load_handle,
            'command_id': command.id, 'run_id': run.id, 'command_sha256': _sha(command.envelope),
            'request_sha256': original['request_sha256'], 'engine_job_id': original['engine_job_id'],
            'parent_manifest_sha256': original['request']['real_manifest_sha256'],
            'target_resource_id': payload['resources']['target']['resource_id'],
            'target_resource_fingerprint': payload['resources']['target']['resource_fingerprint'],
            'accepted_at': run.accepted_at.isoformat(), 'budget': original['supervision_contract'],
            'baseline': original['sample'], 'quality_sha256': quality.contract_sha256,
            'quality_report_sha256': _sha(quality.report), 'contract': contract,
            'stable': stable, 'delta': original['request']['real_routes']['valid']['object_identity'],
            'columns': columns, 'quality_rules': prep.frozen['plan']['quality'], 'specification': specification,
            'parent_evidence_sha256': _sha(_json({key: original[key] for key in
                ('loads', 'journals', 'quality_records', 'ingress')}))}
        now = db.scalar(select(func.clock_timestamp()))
        row = HistoryBuild(command_id=command.id, run_id=run.id, phase='prepared', inputs=inputs,
            result={'input_sha256': _sha(inputs), 'queued_at': now.isoformat(),
                'wake_at': now.isoformat(), 'history_mutation_started': False, 'publication_eligible': False},
            reason=None, updated_at=now)
        db.add(row)
        control.wake_at = now + timedelta(seconds=2)
        return _proof(row)


class HistoryAuthority:
    """Only factory used by the separate worker; never constructed from HTTP data."""
    def __init__(self, *, sessions=Session, policy=None, secrets=None, manifest=None,
                 network_verifier=None, history_manifest=None, history_verifier=None, objects_factory=DorisObjects):
        self.sessions, self.policy, self.secrets = sessions, policy or ResourcePolicy(), secrets or SecretProvider()
        self.deployment = _manifest(manifest)
        self.network_verifier, self.history_verifier = network_verifier, history_verifier
        self.history_deployment = history_manifest
        self.objects_factory = objects_factory
        self.resolver = RealResourceResolver(sessions=sessions, policy=self.policy, secrets=self.secrets,
            manifest=self.deployment)

    def current(self, db, command_id, *, require_route=False, sending=False, inspect_objects=True):
        command, run, prep, payload, resource, reference = _authorized(db, command_id, self.policy, self.secrets)
        row = db.get(HistoryBuild, command_id)
        _require(row is not None and row.inputs.get('version') == HISTORY_VERSION, 'history_intent_missing')
        _require(row.phase not in ('unknown', 'unqualified', 'stopped', 'cleaned') and not row.reason
            and not (row.result or {}).get('control_fence'), 'history_build_veto')
        inputs, result = row.inputs, row.result or {}
        _require(result.get('input_sha256') == _sha(inputs)
            and inputs['command_sha256'] == _sha(command.envelope), 'history_originals_changed')
        attempt = db.get(EngineAttempt, command_id)
        _, request = _original(command, run, attempt)
        supervision, control = db.get(RuntimeSupervision, command_id), db.get(RunControl, command_id)
        from .run_control import ManagedControlEffect
        cleanup = db.scalar(select(ManagedControlEffect).where(ManagedControlEffect.command_id == command_id,
            ManagedControlEffect.kind == 'cleanup', ManagedControlEffect.phase.in_(
                ('accepted', 'unknown', 'dispatching', 'inflight'))))
        _require(cleanup is None, 'history_cleanup_requested')
        _require(run.status in ('engine_finished_awaiting_quality', 'supervision_passed') and supervision is not None
            and not supervision.stop_request and not supervision.reasons and supervision.status == 'finished',
            'history_parent_stopped')
        _gate(db, payload, supervision, self.deployment, self.network_verifier)
        _require(attempt.request_sha256 == inputs['request_sha256'] and request['real_manifest_sha256'] == inputs['parent_manifest_sha256']
            and payload.get('incremental_contract') == inputs['contract']
            and supervision.last_trusted == inputs['baseline'], 'history_parent_originals_changed')
        quality = db.get(QualityRun, run.id)
        _require(quality is not None and quality.finalized and not quality.failures
            and quality.contract_sha256 == inputs['quality_sha256']
            and _sha(quality.report) == inputs['quality_report_sha256'], 'history_delta_quality_changed')
        from .real_finalization import _current
        _, _, _, _, _, original, _, _, _ = _current(db, command_id, self.policy, self.secrets,
            self.deployment, self.network_verifier, self.resolver, history_baseline=inputs['baseline'])
        _require(inputs['parent_evidence_sha256'] == _sha(_json({key: original[key] for key in
            ('loads', 'journals', 'quality_records', 'ingress')})), 'history_parent_journals_changed')
        owner = db.scalar(select(TargetOwnership).where(TargetOwnership.command_id == command_id))
        target = {key: inputs['stable'][key] for key in ('physical_cluster_id', 'database', 'table')}
        _require(owner is not None and owner.identity == target and owner.target_key == _sha(target), 'history_owner_changed')
        entry = _history_gate(inputs, resource, _history_manifest(self.history_deployment), self.history_verifier)
        _require(result.get('deployment_sha256', _sha(_history_manifest(self.history_deployment)))
            == _sha(_history_manifest(self.history_deployment)), 'history_deployment_changed')
        plaintext = self.secrets.open(reference)
        objects = self.objects_factory({**resource, 'host': entry['sql_route']['host']}, plaintext)
        if inspect_objects:
            _require(objects.inspect_stable(target['table']) == inputs['stable'], 'history_stable_identity_changed')
            route = request['real_routes']['valid']
            _require(objects.inspect_shadow(route['target_table'], route['object_run_id'], route['object_command_id'])
                == inputs['delta'], 'history_delta_identity_changed')
        if require_route:
            history = result.get('route')
            _require(isinstance(history, dict), 'history_route_missing')
            current = (objects.inspect_shadow(history['target_table'], history['object_run_id'], history['object_command_id'])
                if inspect_objects else history['object_identity'])
            _require(current == history['object_identity'] and history['backend_route'] == entry['backend_route']
                and history['writer_secret_reference_id'] == reference.id and history['writer_secret_version'] == reference.version,
                'history_object_identity_changed')
            load = db.get(LoadRun, inputs['load_handle'])
            binding = _load_binding(inputs, history)
            _require(load is not None and load.binding == _json(asdict(binding))
                and load.binding_sha256 == _sha(load.binding), 'history_load_binding_changed')
            _require(not load.closed or load.close_id == 'history-eof', 'history_admission_previously_closed')
            _require(row.phase not in ('unknown', 'unqualified') and not row.reason, 'history_build_veto')
            if sending:
                now = db.scalar(select(func.clock_timestamp()))
                _require(row.phase == 'running' and not load.closed
                    and 0 <= (now - load.last_observed_at).total_seconds() <= 6,
                    'history_send_window_closed')
        return row, run, resource, plaintext, reference, entry

    def resolve(self, binding):
        with self.sessions.begin() as db:
            rows = list(db.scalars(select(HistoryBuild).where(HistoryBuild.run_id == binding.run_id)))
            _require(len(rows) == 1, 'history_parent_missing')
            row, _, resource, plaintext, _, _ = self.current(db, rows[0].command_id, require_route=True, sending=True)
            _require(_json(asdict(binding)) == _json(asdict(_load_binding(row.inputs, row.result['route']))),
                'history_binding_mismatch')
            return resource, plaintext, row.result['route']['object_identity'], row.result['route']['backend_route']

    @contextmanager
    def before_send(self, binding):
        with self.sessions.begin() as db:
            rows = list(db.scalars(select(HistoryBuild).where(HistoryBuild.run_id == binding.run_id)))
            _require(len(rows) == 1, 'history_parent_missing')
            row, _, _, _, _, _ = self.current(db, rows[0].command_id, require_route=True, sending=True)
            _require(binding.command_id == row.inputs['load_handle'], 'history_binding_mismatch')
            yield

    def before_batch(self, command_id):
        # Every row checks the durable stop/window. Full authority and object/network
        # checks also run before bounded SQL reads and every external sink dispatch.
        with self.sessions() as db:
            row = db.get(HistoryBuild, command_id)
            load = db.get(LoadRun, row.inputs['load_handle']) if row else None
            supervision = db.get(RuntimeSupervision, command_id)
            now = db.scalar(select(func.clock_timestamp()))
            _require(row is not None and row.phase == 'running' and load is not None
                and not load.closed and supervision is not None and not supervision.stop_request
                and not supervision.reasons and 0 <= (now - load.last_observed_at).total_seconds() <= 6,
                'history_send_window_closed')


def _failure(sessions, command_id, reason='history_worker_result_unknown', *, claim=None):
    with sessions.begin() as db:
        command = db.get(ManagedCommand, command_id)
        if command is None:
            return 'missing'
        lock_tenant(db, command.tenant_id)
        row = db.get(HistoryBuild, command_id)
        run = db.get(ExecutionRun, command.run_id)
        if row and (row.phase in ('finished', 'stopped', 'cleaned') or row.result.get('control_fence')
                or run.status in ('published', 'cleaned')):
            return row.phase
        if row and claim is not None and row.result.get('claim') != claim:
            return row.phase
        if row:
            load = db.get(LoadRun, row.inputs.get('load_handle'))
            if load:
                load.closed, load.close_id = True, reason
            row.phase, row.reason = 'unknown', reason
            row.result = {**row.result, 'publication_eligible': False, 'wake_at': None}
            row.updated_at = db.scalar(select(func.clock_timestamp()))
        supervision = db.get(RuntimeSupervision, command_id)
        if supervision:
            supervision.publication_veto = True
        return 'history_unknown'


def observe_build(command_id, *, authority=None, sessions=Session):
    """Independent formal barrier; called by the ordinary two-second controller."""
    from .history_supervision import observe_history
    authority = authority or HistoryAuthority(sessions=sessions)
    with sessions() as db:
        row = db.get(HistoryBuild, command_id)
        if row is None or row.phase not in ('running', 'verifying', 'finished'):
            return _proof(row) if row else None
        inputs, result = deepcopy(row.inputs), deepcopy(row.result)
        load = db.get(LoadRun, inputs['load_handle'])
        _require(load is not None, 'history_load_missing')
        binding_sha256 = load.binding_sha256
    request = HistorySupervisionInput(load_handle=inputs['load_handle'], binding_sha256=binding_sha256,
        baseline=inputs['baseline'], budget=inputs['budget'], accepted_at=inputs['accepted_at'],
        worker_finished=result.get('stream', {}).get('source_eof') is True,
        previous=result.get('observation', {}).get('sample'))
    # Observe journals before any tenant lock held across a remote send. Waiting for
    # that lock first would hide an in-flight write from the formal barrier.
    first = observe_history(request, sessions=sessions)
    authorized = not first.get('reasons')
    try:
        with sessions.begin() as db:
            if authorized:
                authority.current(db, command_id, require_route=True, inspect_objects=False)
    except Exception:
        authorized = False
    observation = observe_history(HistorySupervisionInput(load_handle=inputs['load_handle'],
        binding_sha256=binding_sha256, baseline=inputs['baseline'], budget=inputs['budget'],
        accepted_at=inputs['accepted_at'], worker_finished=result.get('stream', {}).get('source_eof') is True,
        previous=result.get('observation', {}).get('sample'), authorization_valid=authorized), sessions=sessions)
    with sessions.begin() as db:
        # Same load-before-build order as completion. An older safe observation
        # cannot overwrite a closure committed by another formal observer.
        load = db.scalar(select(LoadRun).where(LoadRun.command_id == inputs['load_handle']).with_for_update())
        row = db.scalar(select(HistoryBuild).where(HistoryBuild.command_id == command_id).with_for_update())
        if load.closed and load.close_id != 'history-eof':
            observation = {**observation, 'phase': 'unsafe',
                'reasons': sorted(set(observation.get('reasons', []) + ['history_admission_previously_closed']))}
        row.result = {**row.result, 'observation': observation}
        if observation['phase'] != 'finished' and observation.get('reasons'):
            row.phase, row.reason = 'unknown', 'history_supervision_veto'
            row.result = {**row.result, 'publication_eligible': False}
        row.updated_at = db.scalar(select(func.clock_timestamp()))
    return observation


class DorisHistorySource:
    """Unbuffered, independently authorized data-plane SQL cursor."""
    def __init__(self, authority, command_id, *, target=False):
        self.authority, self.command_id, self.target = authority, command_id, target

    @contextmanager
    def open(self, descriptor):
        with self.authority.sessions.begin() as db:
            row, _, resource, secret, _, entry = self.authority.current(db, self.command_id, require_route=True)
            _require(descriptor == _descriptor(row), 'history_descriptor_changed')
            table = row.result['route']['object_identity']['table']
            names = ','.join(identifier(c.name) for c in descriptor.columns)
            query = ('SELECT ' + names + ' FROM ' + identifier(descriptor.database) + '.' + identifier(table)
                + ' ORDER BY ' + identifier(descriptor.primary_key)) if self.target else descriptor.select_sql
        with pymysql.connect(host=entry['sql_route']['host'], port=entry['sql_route']['port'],
                user=resource['username'], password=secret, database=resource['database'],
                cursorclass=pymysql.cursors.SSDictCursor, connect_timeout=3, read_timeout=4,
                write_timeout=3, charset='utf8mb4') as connection:
            with connection.cursor() as cursor:
                cursor.execute('SET query_timeout=3')
                cursor.execute(query)
                def rows():
                    while True:
                        with self.authority.sessions.begin() as db:
                            self.authority.current(db, self.command_id, require_route=True)
                        batch = cursor.fetchmany(128)
                        if not batch:
                            return
                        yield from batch
                yield rows()


def _history_column_kind(sql_type):
    kind = column_type(sql_type)[0]
    # SQL FLOAT and DOUBLE share the history stream's finite JSON float form.
    return 'float' if kind == 'double' else kind


def _descriptor(row):
    inputs, binding = row.inputs, row.inputs['contract']['binding']
    return HistoryStreamDescriptor(build_id=inputs['build_id'], load_handle=inputs['load_handle'],
        database=inputs['stable']['database'], stable_table=inputs['stable']['table'],
        delta_table=inputs['delta']['table'], columns=tuple(HistoryColumn(c['name'],
            _history_column_kind(c['type']), c['nullable']) for c in inputs['columns']),
        primary_key=binding['target_primary_key'], updated_at=binding['target_updated_at'],
        select_sql=merge_select(inputs['stable']['database'], inputs['stable']['table'],
            inputs['delta']['table'], inputs['columns'], inputs['contract'])
            + ' ORDER BY ' + identifier(binding['target_primary_key']))


def run_history(command_id, *, sessions=Session, authority=None, source_factory=DorisHistorySource,
                transport_factory=DorisStreamTransport):
    """Single-owner history delivery. Redelivery never resumes a reserved mutation."""
    # A late delivery cannot reopen or invalidate a consumed reservation.
    with sessions() as db:
        row = db.get(HistoryBuild, command_id)
        if row is None:
            return 'missing'
        if row.phase != 'prepared':
            return row.phase
    claim = None
    try:
        authority = authority or HistoryAuthority(sessions=sessions)
        with sessions.begin() as db:
            row, _, resource, secret, reference, entry = authority.current(db, command_id)
            row = db.scalar(select(HistoryBuild).where(HistoryBuild.command_id == command_id)
                .with_for_update().execution_options(populate_existing=True))
            if row.phase != 'prepared':
                return row.phase
            now = db.scalar(select(func.clock_timestamp()))
            row.phase, row.reason = 'creating', None
            row.result = {**row.result, 'claim': str(uuid4()), 'claimed_at': now.isoformat(),
                'deployment_sha256': _sha(_history_manifest(authority.history_deployment)),
                'history_mutation_started': True, 'wake_at': (now + timedelta(seconds=2)).isoformat()}
            spec, inputs = deepcopy(row.inputs['specification']), deepcopy(row.inputs)
            reserved_claim = row.result['claim']
        claim = reserved_claim
        # Durable dispatch marker precedes I/O. CREATE then shares the tenant
        # lock with the permanent fence; a fence winning the gap prevents CREATE.
        with sessions.begin() as db:
            row, _, _, _, _, _ = authority.current(db, command_id)
            _require(row.phase == 'creating' and row.result.get('claim') == claim
                and not row.result.get('control_fence'), 'history_claim_fenced')
            row.result = {**row.result, 'creation_dispatch_started': True}
        with sessions.begin() as db:
            row, _, _, _, _, _ = authority.current(db, command_id)
            _require(row.phase == 'creating' and row.result.get('claim') == claim
                and not row.result.get('control_fence'), 'history_claim_fenced')
            authority.objects_factory({**resource, 'host': entry['sql_route']['host']}, secret).create_shadow(
                spec['target_table'], spec['object_run_id'], command_id, spec['schema'])
        with sessions.begin() as db:
            row, _, _, _, _, _ = authority.current(db, command_id)
            _require(row.phase == 'creating' and row.result.get('claim') == claim
                and not row.result.get('control_fence'), 'history_claim_fenced')
            row.result = {**row.result, 'creation_call_settled': True}
        with sessions.begin() as db:
            row, _, resource, secret, reference, entry = authority.current(db, command_id)
            identity = authority.objects_factory({**resource, 'host': entry['sql_route']['host']}, secret).inspect_shadow(
                spec['target_table'], spec['object_run_id'], command_id)
            _identity_valid(identity, spec)
            route = {**spec, 'object_identity': identity, 'backend_route': entry['backend_route'],
                'writer_secret_reference_id': reference.id, 'writer_secret_version': reference.version}
            row.result = {**row.result, 'route': route}
            binding = _load_binding(row.inputs, route)
        sink = ManagedLoad(transport_factory(authority.resolve, before_send=authority.before_send), sessions=sessions)
        sink.bind(binding)
        with sessions.begin() as db:
            row, _, _, _, _, _ = authority.current(db, command_id, require_route=True)
            _require(row.phase == 'creating', 'history_claim_changed')
            row.phase = 'running'
            descriptor = _descriptor(row)
        initial = observe_build(command_id, sessions=sessions, authority=authority)
        _require(not initial.get('reasons'), 'history_initial_supervision_veto')
        from .history_stream import run_stream
        result = run_stream(descriptor, source=source_factory(authority, command_id), sink=sink,
            before_batch=lambda: authority.before_batch(command_id))
        with sessions.begin() as db:
            row, _, _, _, _, _ = authority.current(db, command_id, require_route=True, sending=True)
            row.phase = 'verifying'
            row.result = {**row.result, 'stream': asdict(result)}
        observation = observe_build(command_id, sessions=sessions, authority=authority)
        _require(observation['phase'] == 'finished' and observation['history_rows'] == result.rows,
            'history_eof_not_confirmed')
        # Final content/quality verification is a separate full streaming read.
        verification = verify_history_content(command_id, descriptor, authority, result)
        with sessions.begin() as db:
            row, _, _, _, _, _ = authority.current(db, command_id, require_route=True)
            _finish_history(db, command_id, verification)
        return 'finished'
    except Exception:
        return _failure(sessions, command_id, claim=claim) if claim is not None else 'history_denied'


def _finish_history(db, command_id, verification):
    """Atomically honor the latest permanent load veto before granting eligibility."""
    row = db.get(HistoryBuild, command_id)
    load = db.scalar(select(LoadRun).where(LoadRun.command_id == row.inputs['load_handle'])
        .with_for_update().execution_options(populate_existing=True))
    row = db.scalar(select(HistoryBuild).where(HistoryBuild.command_id == command_id)
        .with_for_update().execution_options(populate_existing=True))
    observation = row.result.get('observation', {})
    _require(row.phase == 'verifying' and not row.reason and load.closed and load.close_id == 'history-eof'
        and observation.get('phase') == 'finished' and not observation.get('reasons')
        and observation.get('byte_kind') == 'measured', 'history_verification_changed')
    now = db.scalar(select(func.clock_timestamp()))
    _require(0 <= (now - load.last_observed_at).total_seconds() <= 6, 'history_completion_stale')
    row.phase, row.reason = 'finished', None
    row.result = {**row.result, 'verification': verification, 'publication_eligible': True,
        'finished_at': now.isoformat(), 'wake_at': None}


def history_proof(db, command_id):
    """Re-derive publication proof from immutable inputs and original load journals."""
    from .history_supervision import _receipt_counts
    from .runtime_supervision import evaluate_observation, supervision_contract
    row = db.get(HistoryBuild, command_id)
    _require(row is not None and row.phase == 'finished' and not row.reason
        and row.inputs.get('version') == HISTORY_VERSION, 'history_not_finished')
    inputs, result = row.inputs, row.result
    _require(result.get('input_sha256') == _sha(inputs) and result.get('publication_eligible') is True,
        'history_originals_changed')
    load = db.scalar(select(LoadRun).where(LoadRun.command_id == inputs['load_handle']).with_for_update())
    binding = _json(asdict(_load_binding(inputs, result['route'])))
    _require(load is not None and load.closed and load.close_id == 'history-eof'
        and load.binding == binding and load.binding_sha256 == _sha(binding), 'history_load_not_closed_safely')
    batches = list(db.scalars(select(LoadBatch).where(LoadBatch.command_id == inputs['load_handle'])
        .order_by(LoadBatch.partition, LoadBatch.sequence)))
    counts = [_receipt_counts(batch) for batch in batches]
    rows, byte_count = sum(item[0] for item in counts), sum(item[1] for item in counts)
    stream, verification, observation = result['stream'], result['verification'], result['observation']
    expected = {'rows': stream['rows'], 'content_sha256': stream['content_sha256']}
    _require(stream.get('source_eof') is True and stream['batches'] == len(batches) and stream['rows'] == rows
        and verification.get('kind') == 'complete_ordered_source_sink_sha256_v1'
        and verification.get('source') == expected and verification.get('target') == expected
        and verification.get('quality_valid') is True and verification.get('quality_rows') == rows
        and verification.get('quality_rule_sha256') == _sha(inputs['quality_rules']), 'history_complete_proof_invalid')
    _require(observation.get('phase') == 'finished' and not observation.get('reasons')
        and observation.get('history_rows') == rows and observation.get('history_bytes') == byte_count
        and observation.get('byte_kind') == 'measured' and observation.get('load_quiescent') is True,
        'history_original_receipts_changed')
    sample = observation['sample']
    base = inputs['baseline']
    _require(sample['source_read'] == base['source_read'] and sample['evaluated'] == base['evaluated']
        and sample['final_output'] == base['final_output'] + rows
        and sample['sink_bytes'] == base['sink_bytes'] + byte_count, 'history_metering_changed')
    evaluation = evaluate_observation(supervision_contract(inputs['budget']), sample, None,
        datetime.fromisoformat(sample['observed_at']))
    _require(evaluation['status'] == 'finished' and not evaluation['reasons'], 'history_budget_veto')
    return {'version': HISTORY_VERSION, 'input_sha256': result['input_sha256'], 'inputs': deepcopy(inputs),
        'route': deepcopy(result['route']), 'verification': deepcopy(verification),
        'observation': deepcopy(observation), 'stream': deepcopy(stream),
        'load_binding_sha256': load.binding_sha256, 'receipts_sha256': _sha([
            {'label': batch.label, 'receipt': batch.receipt, 'response_sha256': batch.response_sha256, 'backend_id': batch.backend_id}
            for batch in batches])}


def fence_history(command_id, *, sessions=Session, reason='history_stop'):
    """Close admission under the send authority lock; unknown writes stay isolated."""
    from .history_supervision import _receipt_counts
    with sessions.begin() as db:
        command = db.get(ManagedCommand, command_id)
        _require(command is not None, 'real_command_missing')
        lock_tenant(db, command.tenant_id)
        row = db.get(HistoryBuild, command_id)
        if row is None:
            return None
        run = db.get(ExecutionRun, command.run_id)
        if run.status in ('published', 'cleaned'):
            return run.status
        result = row.result or {}
        load = db.scalar(select(LoadRun).where(LoadRun.command_id == row.inputs.get('load_handle'))
            .with_for_update().execution_options(populate_existing=True))
        route = result.get('route')
        safe = load is None and ((not result.get('creation_dispatch_started'))
            or (route is not None and result.get('creation_call_settled') is True))
        now = db.scalar(select(func.clock_timestamp()))
        if load is not None:
            load.closed, load.close_id = True, 'history-control-fence'
            binding = _json(asdict(_load_binding(row.inputs, result['route']))) if result.get('route') else None
            batches = list(db.scalars(select(LoadBatch).where(LoadBatch.command_id == load.command_id)))
            try:
                _require(binding is not None and load.binding == binding and load.binding_sha256 == _sha(binding),
                    'history_fence_binding_changed')
                for batch in batches:
                    _receipt_counts(batch)
                    _require(batch.receipt_at is not None and isinstance(batch.response_sha256, str)
                        and re.fullmatch(r'[0-9a-f]{64}', batch.response_sha256)
                        and batch.backend_id in load.binding['backend_ids'], 'history_fence_receipt_origin_invalid')
                safe = True
            except (ValueError, KeyError, TypeError):
                safe = False
        # Match completion's load-before-build lock order and serialize the terminal fence.
        row = db.scalar(select(HistoryBuild).where(HistoryBuild.command_id == command_id)
            .with_for_update().execution_options(populate_existing=True))
        if row.phase in ('published', 'cleaned'):
            return row.phase
        if row.phase not in ('finished', 'unknown', 'unqualified', 'stopped'):
            row.phase = 'stopped'
        row.reason = row.reason or reason
        row.result = {**result, 'publication_eligible': False, 'wake_at': None,
            'control_fence': {'admission_closed': True, 'load_quiescent': safe,
                'load_handle': row.inputs.get('load_handle'),
                'route_sha256': _sha(result.get('route')), 'observed_at': now.isoformat()}}
        row.updated_at = now
        supervision = db.get(RuntimeSupervision, command_id)
        if supervision:
            supervision.publication_veto = True
        return 'history_stopped' if safe else 'history_stop_pending'


def history_tick(command_id, *, sessions=Session, authority=None):
    """Independent formal observation; never reopens the completed delta ingress."""
    with sessions() as db:
        row = db.get(HistoryBuild, command_id)
        if row is None:
            return None
        phase = row.phase
        run = db.get(ExecutionRun, row.run_id)
        if run is not None and run.status in ('supervision_passed', 'published') and phase == 'finished':
            return run.status
    if phase in ('unknown', 'unqualified'):
        return 'history_unknown'
    if phase == 'prepared':
        return 'engine_finished_awaiting_quality'
    if phase == 'creating':
        with sessions() as db:
            row = db.get(HistoryBuild, command_id)
            age = (db.scalar(select(func.clock_timestamp())) - row.updated_at).total_seconds()
        if age > 6:
            return _failure(sessions, command_id, 'history_creation_unknown')
        return 'engine_finished_awaiting_quality'
    authority = authority or HistoryAuthority(sessions=sessions)
    observed = observe_build(command_id, sessions=sessions, authority=authority)
    if observed.get('reasons'):
        return 'history_unknown'
    with sessions.begin() as db:
        row, run, _, _, _, _ = authority.current(db, command_id, require_route=True, inspect_objects=False)
        if row.phase != 'finished':
            return 'engine_finished_awaiting_quality'
        proof = history_proof(db, command_id)
        quality = db.get(QualityRun, run.id)
        control = db.get(RunControl, command_id)
        supervision = db.get(RuntimeSupervision, command_id)
        _require(run.status in ('engine_finished_awaiting_quality', 'supervision_passed'), 'history_run_changed')
        supervision.publication_veto = False
        run.status = 'supervision_passed'
        control.wake_at = None
        control.facts = {**control.facts,
            'real_finalization': {'status': 'history_finalized', 'publication_eligible': True,
                'published': False, 'ownership_retained': True},
            'history_proof_sha256': _sha(proof),
            'quality_finalized': {'run_id': run.id, 'contract_sha256': quality.contract_sha256},
            'load_quiescence': {'complete': True, 'admission_closed': True, 'load_quiescent': True,
                'external_route_verified': True, 'object_identity_verified': True,
                'engine_job_id': run.engine_job_id,
                'route_command_ids': quality.contract['route_commands']}}
        return run.status


def _content_digest(source, descriptor, rules, guard):
    """Verify every row, strict PK uniqueness and approved target quality rules."""
    digest, count, previous = hashlib.sha256(), 0, None
    names = [column.name for column in descriptor.columns]
    with source.open(descriptor) as rows:
        for row in rows:
            guard()
            _require(isinstance(row, dict) and set(row) == set(names), 'history_content_shape_invalid')
            try:
                normalized = [normalize_history_value(column, row[column.name]) for column in descriptor.columns]
            except (TypeError, ValueError, OverflowError):
                _require(False, 'history_content_type_invalid')
            key = row[descriptor.primary_key]
            _require(type(key) is int and (previous is None or previous < key), 'history_content_primary_key_invalid')
            previous = key
            for rule in rules:
                value = row[rule['field']]
                if rule['kind'] == 'not_null':
                    _require(value is not None, 'history_quality_not_null')
                elif rule['kind'] == 'numeric_range':
                    valid_number = ((type(value) is int)
                        or (type(value) is float and math.isfinite(value))
                        or (isinstance(value, Decimal) and value.is_finite()))
                    try:
                        number = Decimal(str(value)) if valid_number else None
                        minimum = (Decimal(str(rule['minimum']))
                            if rule.get('minimum') is not None else None)
                        maximum = (Decimal(str(rule['maximum']))
                            if rule.get('maximum') is not None else None)
                        in_range = (number is not None
                            and (minimum is None or number >= minimum)
                            and (maximum is None or number <= maximum))
                    except (InvalidOperation, ValueError, TypeError):
                        in_range = False
                    _require(in_range, 'history_quality_numeric_range')
                else:
                    raise ValueError('history_quality_rule_unsupported')
            digest.update((json.dumps(normalized, ensure_ascii=False,
                separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8'))
            count += 1
    return {'rows': count, 'content_sha256': digest.hexdigest()}


def verify_history_content(command_id, descriptor, authority, streamed):
    with authority.sessions.begin() as db:
        row, _, _, _, _, _ = authority.current(db, command_id, require_route=True)
        rules = deepcopy(row.inputs['quality_rules'])
    def guard():
        with authority.sessions() as db:
            row = db.get(HistoryBuild, command_id)
            load = db.get(LoadRun, row.inputs['load_handle'])
            supervision = db.get(RuntimeSupervision, command_id)
            now = db.scalar(select(func.clock_timestamp()))
            _require(row.phase == 'verifying' and not row.reason and load.closed and load.close_id == 'history-eof'
                and supervision is not None and not supervision.stop_request and not supervision.reasons
                and 0 <= (now - load.last_observed_at).total_seconds() <= 6, 'history_verification_window_closed')
    expected = {'rows': streamed.rows, 'content_sha256': streamed.content_sha256}
    # Independently reread both source expression and physical sink. Matching all
    # three streams proves complete content, not a row-count/sample equivalence.
    source = _content_digest(DorisHistorySource(authority, command_id), descriptor, rules, guard)
    target = _content_digest(DorisHistorySource(authority, command_id, target=True), descriptor, rules, guard)
    _require(source == expected and target == expected, 'history_complete_content_mismatch')
    return {'kind': 'complete_ordered_source_sink_sha256_v1', 'source': source, 'target': target,
        'quality_rows': target['rows'], 'quality_rule_sha256': _sha(rules), 'quality_valid': True}
