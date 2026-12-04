"""#23 public HTTP/real PG contract evidence; profiled schema is a fixture, not L2."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch

from app import main
from app.connector_policy import fingerprint
from app.models import Account, Connection, MetadataProfile, SecretReference
from verify_real_runtime_fixtures import database


async def verify(sessions):
    resources = {}
    plan = {'version': 'etl-plan-v1', 'mode': 'bounded_incremental',
        'incremental': {'updated_at': 'updated_at_us', 'encoding': 'utc_epoch_microseconds',
            'lookback_us': 100, 'upper': {'updated_at_us': 1000, 'primary_key': 9}},
        'current_dimension': {'table': 'users', 'primary_key': 'user_id', 'foreign_key': 'user_id',
            'updated_at': 'changed_us', 'lookback_us': 50,
            'upper': {'updated_at_us': 2000, 'primary_key': 99},
            'mappings': [{'source': 'name', 'target': 'current_name'}]},
        'mappings': [{'source': field, 'target': field} for field in ('id', 'updated_at_us', 'value')],
        'quality': [], 'allow_empty': True}
    with sessions.begin() as db:
        for side, kind in (('source', 'mysql'), ('target', 'doris')):
            columns = [{'name': 'id', 'type': 'bigint', 'nullable': False, 'key': 'PRI' if side == 'source' else ''},
                {'name': 'updated_at_us', 'type': 'bigint', 'nullable': False, 'key': ''},
                {'name': 'value', 'type': 'varchar(32)', 'nullable': False, 'key': ''}]
            table = {'name': 'orders_' + side, 'columns': columns}
            tables = [table] if side == 'target' else [table,
                {'name': 'users', 'columns': [{'name': 'user_id', 'type': 'bigint', 'nullable': False, 'key': 'PRI'},
                    {'name': 'changed_us', 'type': 'bigint', 'nullable': False, 'key': ''},
                    {'name': 'name', 'type': 'varchar(32)', 'nullable': True, 'key': ''}]}]
            resource = {'kind': kind, 'direction': side, 'host': 'fixture.invalid', 'port': 3306,
                'database': 'fixture', 'tables': [item['name'] for item in tables], 'username': 'probe'}
            if side == 'target':
                resource['physical_cluster_id'] = 'fixture-cluster'
            resources[side] = resource
            reference = SecretReference(id=str(uuid4()), tenant_id='tenant', project_id='project', version=1,
                nonce=b'fixture', ciphertext=b'fixture')
            db.add(reference)
            db.flush()
            connection = Connection(id=str(uuid4()), tenant_id='tenant', project_id='project', name=side,
                resource_id=side, kind=kind, direction=side, status='ready', resource_fingerprint=fingerprint(resource),
                secret_reference_id=reference.id, secret_version=1)
            db.add(connection)
            db.flush()
            profile = MetadataProfile(id=str(uuid4()), tenant_id='tenant', project_id='project',
                connection_id=connection.id, secret_reference_id=reference.id, secret_version=1, resource_id=side,
                resource_fingerprint=fingerprint(resource), schema_hash=fingerprint(tables), content={'tables': tables})
            db.add(profile)
            plan[side] = {'connection_id': connection.id, 'profile_id': profile.id, 'table': table['name']}
    def fixture_db():
        with sessions.begin() as db:
            yield db
    def fixture_actor():
        with sessions() as db:
            return db.get(Account, 'maker')
    previous = main.app.dependency_overrides.copy()
    previous_policy = getattr(main.app.state, 'connector_policy', None)
    previous_secrets = getattr(main.app.state, 'secret_provider', None)
    main.app.state.secret_provider = SimpleNamespace(open=lambda reference: {})
    main.app.dependency_overrides[main.database] = fixture_db
    main.app.dependency_overrides[main.current_actor] = fixture_actor
    main.app.state.connector_policy = SimpleNamespace(get=lambda key: resources.get(key))
    class Response:
        def __init__(self, status, content):
            self.status_code, self.text = status, content.decode()
        def json(self):
            return json.loads(self.text)
    class Client:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def request(self, method, path, body=None):
            raw, messages = json.dumps(body).encode() if body else b'', []
            async def receive():
                return {'type': 'http.request', 'body': raw, 'more_body': False}
            async def send(message):
                messages.append(message)
            await main.app({'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                'method': method, 'scheme': 'http', 'path': path, 'raw_path': path.encode(),
                'query_string': b'', 'headers': [(b'content-type', b'application/json')],
                'client': ('127.0.0.1', 1234), 'server': ('fixture', 80)}, receive, send)
            return Response(next(m['status'] for m in messages if m['type'] == 'http.response.start'),
                b''.join(m.get('body', b'') for m in messages if m['type'] == 'http.response.body'))
        async def post(self, path, json):
            return await self.request('POST', path, json)
        async def get(self, path):
            return await self.request('GET', path)
    try:
        async with Client() as api:
            base = '/api/tenants/tenant/projects/project/studio'
            response = await api.post(base + '/validate', json={'plan': plan})
            assert response.status_code == 200, response.text
            review = response.json()
            assert review['passed'], review['gates']
            contract = review['execution_facts']['incremental_contract']
            assert contract['before'] is None and contract['lower_updated_at_us'] == 0
            assert contract['upper'] == plan['incremental']['upper']
            assert contract['merge'] == 'complete_history_pk_latest_v1'
            assert contract['dimension']['semantics'] == 'current_user_not_order_time_as_of'
            assert contract['dimension']['schema']['columns'][-1]['name'] == 'current_name'
            assert contract['dimension']['lower_updated_at_us'] == 0
            saved = await api.post(base + '/candidates', json={'name': '订单有界增量', 'plan': plan})
            assert saved.status_code == 201, saved.text
            candidate = saved.json()
            assert (await api.get(base + '/candidates/' + candidate['id'])).json() == candidate
            version = await api.post(base.removesuffix('/studio') + '/versions',
                json={'candidate_id': candidate['id'], 'expected_revision': candidate['revision']})
            assert version.status_code == 201, version.text
            frozen = version.json()['frozen']
            assert frozen['execution_facts']['incremental_contract'] == contract
            assert frozen['normalized_plan']['incremental'] == plan['incremental']
            # Public Preparation HTTP now calls the shared HTTP/schedule factory.
            # Only the external metadata probe is a fixture; authorization, frozen
            # facts, hashes and durable approval intent are the real implementation.
            with patch('app.preparations.inspect_resource', side_effect=lambda resource, credential:
                    {'tables': [next(table for side in ('source', 'target')
                        for table in [frozen['execution_facts'][side]['schema']]
                        if resource is resources[side])]}):
                prepared = await api.post(base.removesuffix('/studio') + '/preparations',
                    json={'version_id': version.json()['id']})
            assert prepared.status_code == 201, prepared.text
            prepared_facts = prepared.json()['frozen']
            assert prepared_facts['execution_facts']['incremental_contract'] == contract
            assert '完整历史' in prepared_facts['impact']['mode']
            assert '完整历史' in prepared_facts['metrics']['amplification']
            assert prepared_facts['approval_slots'] == ['data', 'security']
            assert 'schedule_trigger' not in prepared_facts
            for change in ({'incremental': None}, {'mode': 'bounded_full'},
                {'incremental': {**plan['incremental'], 'lookback_us': 86400000001}},
                {'incremental': {**plan['incremental'], 'upper': {'updated_at_us': 1000, 'primary_key': 9007199254740992}}},
                {'incremental': {**plan['incremental'], 'encoding': 'datetime'}}):
                rejected = (await api.post(base + '/validate', json={'plan': {**deepcopy(plan), **change}})).json()
                assert rejected['passed'] is False and rejected['execution_facts'] is None, change
            legacy = deepcopy(plan)
            legacy['mode'] = 'bounded_full'
            del legacy['incremental']
            full = (await api.post(base + '/validate', json={'plan': legacy})).json()
            assert full['passed'] and 'incremental' not in full['normalized_plan']
            assert 'incremental_contract' not in full['execution_facts']
            from app.incremental import Watermark
            prior_cursor = {'updated_at_us': 900, 'primary_key': 8}
            with sessions.begin() as db:
                db.add(Watermark(key=contract['key'], tenant_id='tenant', project_id='project',
                    binding=contract['binding'], revision=1, cursor=prior_cursor,
                    canonical_source={'physical_identity': {'table': 'owned-history'}},
                    dimension_state=None, snapshot_id=str(uuid4()), confirmed_at=datetime.now(timezone.utc)))
            current = (await api.post(base + '/validate', json={'plan': plan})).json()
            assert current['passed'], current['gates']
            resumed = current['execution_facts']['incremental_contract']
            assert resumed['before']['cursor'] == prior_cursor and resumed['lower_updated_at_us'] == 800
            moved_dimension = deepcopy(plan)
            moved_dimension['current_dimension']['table'] = 'other_users'
            assert not (await api.post(base + '/validate', json={'plan': moved_dimension})).json()['passed']
            backwards = deepcopy(plan)
            backwards['incremental']['upper'] = {'updated_at_us': 900, 'primary_key': 7}
            assert not (await api.post(base + '/validate', json={'plan': backwards})).json()['passed']
    finally:
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(previous)
        main.app.state.connector_policy = previous_policy
        main.app.state.secret_provider = previous_secrets


def run():
    # Compiler API evidence intentionally excludes real writer/network gates.
    with database() as (sessions, signer):
        original = os.environ['EXECUTION_ADAPTER']
        os.environ['EXECUTION_ADAPTER'] = 'disabled'
        try:
            asyncio.run(verify(sessions))
        finally:
            os.environ['EXECUTION_ADAPTER'] = original
    print(json.dumps({'level': 'public_http_real_pg_contract', 'real_l2_qualified': False,
        'passed': ['finite incremental plan accepted/persisted/version frozen',
            'shared preparation factory retains incremental frozen impact, metering and dual approval',
            'unsafe cursor/encoding/lookback rejected',
            'legacy full plan retains absent optional fields', 'persisted watermark freezes inclusive lookback',
            'same timestamp backwards primary key rejected']}))


if __name__ == '__main__':
    run()
