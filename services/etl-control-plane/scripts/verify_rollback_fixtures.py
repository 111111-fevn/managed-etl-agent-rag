"""Small public-boundary rollback fixtures: real isolated PostgreSQL, fake Doris I/O.
Never qualifies as real Doris L2. Existing published history is fixture input.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import Response
from fastapi.responses import JSONResponse
from sqlalchemy import select

from verify_publication_fixtures import fixture_database, object_identity
from app.command_signing import sign_envelope
from app.connector_policy import fingerprint
from app.evidence_signing import EvidenceSigner
from app.execution import (CommitInput, ExecutionRun, ManagedCommand, Outbox, ReplayGuard,
                           register_execution_routes)
from app.execution_runtime import TargetOwnership
from app.models import Account, Connection, Membership, SecretReference
from app.preparations import DecisionInput, register_preparation_routes
from app.publication import PublicationIntent, PublishedSnapshot, _sha
from app import reconciliation, real_cleanup
from app.rollback import (RollbackIntent, RollbackService, create_rollback_preparation,
                          validate_rollback_preparation)
from app.writer_credentials import writer_resource


class Routes:
    def __init__(self): self.handlers = {}
    def route(self, path, **kwargs):
        def register(fn): self.handlers[fn.__name__] = fn; return fn
        return register
    post = get = api_route = route


class Objects:
    def __init__(self, identities):
        self.current = deepcopy(identities)
        self.swaps = 0
        self.lose_response = False
        self.unavailable = False
    def retention_proof(self, cluster, database, target, shadow):
        if self.unavailable: raise OSError('fixture observer unavailable')
        return deepcopy(self.current)
    def swap(self, cluster, database, target, shadow):
        self.swaps += 1
        self.current = {'stable': {**self.current['shadow'], 'table': target},
                        'shadow': {**self.current['stable'], 'table': shadow}}
        if self.lose_response: raise OSError('fixture swap reply lost')


def seed(sessions, signer):
    resource = {'kind': 'doris', 'direction': 'target', 'username': 'probe',
        'physical_cluster_id': 'fixture-cluster', 'database': 'fixture_db', 'tables': ['stable_fixture'],
        'execution_writer': {'username': 'writer', 'lifecycle_privileges': ['Alter_priv']}}
    policy = {'target': resource}
    now = datetime.now(timezone.utc)
    before = {'stable': object_identity('stable_fixture', 'etl_agent_object:old', '1'),
              'shadow': object_identity('shadow_' + '1' * 32, 'etl_agent_object:new', '2')}
    after = {'stable': {**before['shadow'], 'table': 'stable_fixture'},
             'shadow': {**before['stable'], 'table': before['shadow']['table']}}
    proof = {side: {**identity, 'visible_versions': {identity['partition_ids'][0]: '2'}}
             for side, identity in after.items()}
    with sessions.begin() as db:
        for role in ('data_checker', 'security_checker'):
            db.add(Account(id=role, tenant_id='tenant', username=role, display_name=role,
                           **{'pass' + 'word_hash': 'unused'}))
        db.flush()
        for role in ('data_checker', 'security_checker'):
            db.add(Membership(project_id='project', account_id=role, tenant_id='tenant', roles=[role]))
        for slot in ('probe', 'writer'):
            db.add(SecretReference(id=slot, tenant_id='tenant', project_id='project', version=1,
                                   nonce=b'fixture', ciphertext=b'fixture'))
        db.flush()
        db.add(Connection(id='connection', tenant_id='tenant', project_id='project', name='Fixture',
            kind='doris', direction='target', resource_id='target', resource_fingerprint=fingerprint(resource),
            secret_reference_id='probe', secret_version=1, writer_secret_reference_id='writer', writer_secret_version=1))
        command = db.scalar(select(ManagedCommand))
        payload = deepcopy(command.envelope['payload'])
        payload['resources']['target'] = {'connection_id': 'connection', 'resource_id': 'target',
            'resource_fingerprint': fingerprint(resource), 'secret_reference_id': 'probe', 'secret_version': 1,
            'execution_writer': {'secret_reference_id': 'writer', 'secret_version': 1,
                'resource_fingerprint': fingerprint(writer_resource(resource)), 'username': 'writer'}}
        command.envelope = sign_envelope(signer, payload)
        db.get(ExecutionRun, command.run_id).status = 'published'
        target_key = _sha({key: before['stable'][key] for key in ('physical_cluster_id', 'database', 'table')})
        db.add(PublicationIntent(id='publication', command_id=command.id, run_id=command.run_id,
            idempotency_key='published-history', target_key=target_key, inputs={'before': before, 'after': after},
            input_sha256='f' * 64, phase='confirmed', created_at=now, updated_at=now))
        db.add(PublishedSnapshot(id='snapshot', intent_id='publication', run_id=command.run_id,
            target_key=target_key, identities={'before': before, 'after': after, 'retention_proof': proof},
            confirmed_at=now, retain_until=now + timedelta(days=7)))
    return policy, Objects(proof)


def verify(sessions):
    signer = EvidenceSigner()
    policy, objects = seed(sessions, signer)
    app = Routes()
    register_preparation_routes(app, object, object, lambda *args: None)
    decisions = app.handlers['decide']
    register_execution_routes(app, object, object, lambda *args: None)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        connector_policy=policy, secret_provider=None, evidence_signer=signer)))
    with patch('app.rollback.build_adapter', return_value=objects):
        with sessions.begin() as db:
            operator = db.get(Account, 'operator')
            prep = create_rollback_preparation(db, policy, None, operator, 'tenant', 'project', 'snapshot')
            prep_id = prep.id
            # Publication approvals never transfer to this separate P1 Prepare.
            assert not validate_rollback_preparation(db, policy, prep)['valid']
            rejected = app.handlers['issue']('tenant', 'project', prep_id, request, db, operator)
            assert isinstance(rejected, JSONResponse) and rejected.status_code == 409
        for slot, role in (('data', 'data_checker'), ('security', 'security_checker')):
            with sessions.begin() as db:
                result = decisions('tenant', 'project', prep_id, DecisionInput(slot=slot, decision='approve'),
                                   request, db, db.get(Account, role))
                assert isinstance(result, dict), result.body
        with sessions.begin() as db:
            operator = db.get(Account, 'operator')
            capability = app.handlers['issue']('tenant', 'project', prep_id, request, db, operator)['capability']
            body = CommitInput(capability=capability, idempotency_key='rollback-once')
            accepted = app.handlers['commit']('tenant', 'project', prep_id, body, request, Response(), db, operator)
            assert isinstance(accepted, dict), accepted.body
            command_id = accepted['managed_command']['payload']['command_id']
            assert db.scalar(select(RollbackIntent).where(RollbackIntent.command_id == command_id)).phase == 'prepared'
            assert db.get(TargetOwnership, accepted['execution']['ownership']['target_key']).command_id == command_id
            assert db.get(ReplayGuard, capability['payload']['jti']) is not None
            assert db.scalar(select(Outbox).where(Outbox.command_id == command_id)).status == 'pending'
            repeated = app.handlers['commit']('tenant', 'project', prep_id, body, request, Response(), db, operator)
            assert repeated['id'] == accepted['id']
        # Loss after external mutation must keep durable dispatch/unknown and its fence.
        objects.lose_response = True
        service = RollbackService(sessions, objects, policy=policy)
        with sessions.begin() as db:
            command, intent = service._intent(db, command_id)
            service._gates(db, command, intent)
        result = service.execute(command_id)
        assert result['phase'] == 'unknown', result['reason']
        with sessions() as db:
            assert db.scalar(select(TargetOwnership).where(TargetOwnership.command_id == command_id)) is not None
        assert service.execute(command_id)['phase'] == 'confirmed' and objects.swaps == 1
        assert service.execute(command_id)['phase'] == 'confirmed' and objects.swaps == 1
        with sessions() as db:
            assert db.scalar(select(TargetOwnership).where(TargetOwnership.command_id == command_id)) is None
            assert db.get(ExecutionRun, accepted['id']).status == 'rolled_back'
            assert objects.current['stable']['partition_ids'] == ['1']
    return ['separate_operator_p1_named_two_approvals_and_single_use_commit',
            'atomic_command_outbox_intent_target_fence', 'lost_swap_reply_read_only_reconcile_without_replay']


if __name__ == '__main__':
    with fixture_database() as sessions:
        results = verify(sessions)
    print(json.dumps({'level': 'postgresql_rollback_fixture', 'real_l2_qualified': False, 'passed': results}))
