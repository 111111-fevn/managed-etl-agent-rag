"""L1 public repair HTTP/real PG: incremental business edits require a human."""
from copy import deepcopy
import json
from pathlib import Path
from app import main as application
from app.connector_policy import fingerprint
from app.model_profiles import ModelProfiles
from app.models import MetadataProfile
from isolated_api_fixture import isolated_api
from verify_identity import Client
from verify_design_repair_http import model_peer, SENTINEL


def main():
    credentials = json.loads(Path('/run/identity/bootstrap-demo.json').read_text(encoding='utf-8'))
    with model_peer() as (port, calls, replies), isolated_api('incremental_repair22', 8135) as (session, schema):
        application.app.state.model_profiles = ModelProfiles.from_environment({
            'DESIGN_MODEL_PROFILES_JSON': json.dumps([{'id': 'primary', 'label': '增量修复测试',
                'model': 'primary-model', 'base_url': f'http://127.0.0.1:{port}/v1', 'api_key_env': 'L1_KEY'}]),
            'L1_KEY': SENTINEL})
        maker = Client('http://127.0.0.1:8135', [SENTINEL]); maker.login(credentials, 'maker')
        base = f"/api/tenants/{credentials['tenant_id']}/projects/{credentials['project_id']}/studio"
        plan = deepcopy(next(c['plan'] for c in maker.call('GET', base + '/candidates') if c['assessment']['passed']))
        # Only this disposable PG clone receives profiled timestamp fixture columns.
        # No source data or deployed metadata is changed; this is protocol L1 evidence.
        primary_mapping = plan['mappings'][0]
        with session.begin() as db:
            for side in ('source', 'target'):
                profile = db.get(MetadataProfile, plan[side]['profile_id'])
                content = deepcopy(profile.content)
                table = next(t for t in content['tables'] if t['name'] == plan[side]['table'])
                for column in table['columns']:
                    if side == 'source': column['key'] = ''
                    if column['name'] == primary_mapping[side]:
                        column.update(type='bigint', nullable=False, key='PRI' if side == 'source' else '')
                for name in ('updated_at_us', 'alternate_updated_at_us'):
                    table['columns'].append({'name': name, 'type': 'bigint', 'nullable': False, 'key': ''})
                profile.content = content
                profile.schema_hash = fingerprint([{'name': t['name'], 'columns': t['columns']} for t in content['tables']])
        plan['mappings'].extend({'source': name, 'target': name, 'operation': 'direct'}
            for name in ('updated_at_us', 'alternate_updated_at_us'))
        plan['mode'] = 'bounded_incremental'
        plan['incremental'] = {'updated_at': 'updated_at_us', 'encoding': 'utc_epoch_microseconds',
            'lookback_us': 10, 'upper': {'updated_at_us': 100, 'primary_key': 9}}
        review = maker.call('POST', base + '/validate', {'plan': plan})
        assert review['passed'], review['gates']
        refs = [{'profile_id': plan[side]['profile_id'], 'table': plan[side]['table']} for side in ('source', 'target')]
        for change in ({'upper': {'updated_at_us': 200, 'primary_key': 9}}, {'lookback_us': 20},
                {'updated_at': 'alternate_updated_at_us'}, {'upper': {'updated_at_us': 100, 'primary_key': 10}}):
            broken = deepcopy(plan); broken['mappings'][0]['operation'] = 'typo'
            replies.append({'plan': broken})
            row = maker.call('POST', base + '/workflows', {'name': '增量业务保护', 'requirement': '仅修复语法',
                'profile_id': 'primary', 'metadata': refs}, expected=201)
            assert row['status'] == 'blocked'
            after = deepcopy(plan); after['incremental'].update(change)
            replies.append({'plan': after})
            path = base + '/workflows/' + row['id']
            repaired = maker.call('POST', path + '/repair', {'expected_revision': row['revision']})
            assert repaired['status'] == 'human_required', repaired
            assert repaired['failure'] == {'code': 'protected_change', 'fields': ['incremental']}
            assert repaired['plan'] == broken and repaired['candidate_id'] is None
            history = repaired['repair_history'][-1]
            assert history['assessment']['passed'] and history['before'] == broken and history['after'] == after
            context = json.loads(calls[-1]['messages'][-1]['content'])
            assert context['plan']['incremental'] == plan['incremental']
            restored = maker.call('GET', path)
            assert restored['plan'] == broken and restored['status'] == 'human_required'
            count = len(calls)
            maker.call('POST', path + '/repair', {'expected_revision': restored['revision']}, expected=409)
            assert len(calls) == count
        print(json.dumps({'passed': True, 'level': 'L1 HTTP / real PostgreSQL',
            'incremental_edits': ['upper timestamp', 'upper primary key', 'lookback_us', 'updated_at'],
            'full_gates_pass_then_human_required': True, 'old_plan_preserved': True}))
    del application.app.state.model_profiles


if __name__ == '__main__':
    main()
