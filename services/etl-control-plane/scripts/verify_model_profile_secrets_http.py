"""L1 public HTTP + real PG: managed model SecretReference and bounded retries."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
from uuid import uuid4
from sqlalchemy import text

from app import main as application
from app.model_profiles import ModelProfiles
from app.models import SecretReference
from isolated_api_fixture import isolated_api
from verify_identity import Client
from verify_design_repair_http import model_peer, SENTINEL


def main():
    credentials = json.loads(Path('/run/identity/bootstrap-demo.json').read_text(encoding='utf-8'))
    other = json.loads(Path('/run/identity/bootstrap-isolation.json').read_text(encoding='utf-8'))
    forbidden = [SENTINEL]
    tenant, project = credentials['tenant_id'], credentials['project_id']
    reference_id = str(uuid4())
    with model_peer() as (port, calls, replies), isolated_api('model_secret22', 8134) as (session, schema):
        profile = {'id': 'scoped', 'label': '受管设计模型', 'model': 'scoped-model',
            'base_url': f'http://127.0.0.1:{port}/v1', 'timeout_seconds': 2, 'max_retries': 1,
            'secret_reference_id': reference_id, 'secret_tenant_id': tenant, 'secret_project_id': project,
            'bootstrap_key_env': 'MODEL_BOOTSTRAP_KEY'}
        def configure(entries, bootstrap=None):
            environment = {'DESIGN_MODEL_PROFILES_JSON': json.dumps(entries)}
            if bootstrap is not None: environment['MODEL_BOOTSTRAP_KEY'] = bootstrap
            application.app.state.model_profiles = ModelProfiles.from_environment(environment)
        configure([profile], SENTINEL)
        maker, auditor, outsider = [Client('http://127.0.0.1:8134', forbidden) for _ in range(3)]
        maker.login(credentials, 'maker'); auditor.login(credentials, 'auditor'); outsider.login(other, 'maker')
        base = f'/api/tenants/{tenant}/projects/{project}/studio'
        listed = maker.call('GET', base + '/model-profiles')
        assert listed[0]['source'] == 'managed_secret' and listed[0]['timeout_seconds'] == 2
        assert listed[0]['max_retries'] == 1
        for hidden in (reference_id, 'secret_reference_id', 'bootstrap_key_env', 'base_url', SENTINEL):
            assert hidden not in json.dumps(listed)
        outsider.call('GET', base + '/model-profiles', expected=403)
        plan = deepcopy(next(c['plan'] for c in maker.call('GET', base + '/candidates') if c['assessment']['passed']))
        refs = [{'profile_id': plan[k]['profile_id'], 'table': plan[k]['table']} for k in ('source', 'target')]
        def create(profile_id='scoped'):
            return maker.call('POST', base + '/workflows', {'name': '受管模型凭据验证',
                'requirement': '仅使用授权字段与规则', 'metadata': refs, 'profile_id': profile_id}, expected=201)
        # A transient transport retry is one logical design generation.
        replies.extend(['failure', {'questions': ['确认规则？']}])
        row = create()
        assert row['status'] == 'interrupted' and len(calls) == 2, row
        with session() as db:
            reference = db.get(SecretReference, reference_id)
            assert reference is not None and reference.tenant_id == tenant and reference.project_id == project
            original = (bytes(reference.nonce), bytes(reference.ciphertext))
            assert SENTINEL.encode() not in original[1]
            assert application.app.state.secret_provider.open(reference) == SENTINEL
        # Deployment bootstrap is removed; subsequent requests use the encrypted row.
        persisted = {k: v for k, v in profile.items() if k != 'bootstrap_key_env'}
        configure([persisted])
        replies.append({'plan': plan})
        resumed = maker.call('POST', base + '/workflows/' + row['id'] + '/resume',
            {'expected_revision': row['revision'], 'answer': '是'})
        assert resumed['status'] == 'ready'
        # A different bootstrap value must never overwrite a live reference.
        configure([profile], 'DIFFERENT_BOOTSTRAP_KEY')
        broken = deepcopy(plan); broken['mappings'][0]['operation'] = 'typo'
        replies.append({'plan': broken}); blocked = create()
        assert blocked['status'] == 'blocked'
        replies.extend(['failure', {'plan': plan}]); count = len(calls)
        repaired = maker.call('POST', base + '/workflows/' + blocked['id'] + '/repair',
            {'expected_revision': blocked['revision'], 'profile_id': 'scoped'})
        assert repaired['status'] == 'ready' and repaired['repair_count'] == 1 and len(calls) == count + 2
        with session() as db:
            stored = db.get(SecretReference, reference_id)
            assert (bytes(stored.nonce), bytes(stored.ciphertext)) == original
            assert application.app.state.secret_provider.open(stored) == SENTINEL
        # Configured scope is enforced even for an otherwise authorized Maker.
        for field, value in [('secret_tenant_id', other['tenant_id']), ('secret_project_id', other['project_id'])]:
            configure([{**persisted, field: value}]); count = len(calls)
            denied = create()
            assert denied['status'] == 'failed' and denied['failure']['code'] == 'model_profile_scope_invalid'
            assert len(calls) == count
        configure([persisted]); replies.append({'plan': broken}); blocked = create()
        with session.begin() as db:
            db.get(SecretReference, reference_id).revoked_at = datetime.now(timezone.utc)
        count = len(calls)
        denied = create()
        assert denied['status'] == 'failed' and denied['failure']['code'] == 'model_not_configured'
        path = base + '/workflows/' + blocked['id']
        maker.call('POST', path + '/repair', {'expected_revision': blocked['revision'], 'profile_id': 'scoped'}, expected=422)
        auditor.call('POST', path + '/repair', {'expected_revision': blocked['revision'], 'profile_id': 'scoped'}, expected=403)
        assert maker.call('GET', path)['repair_count'] == 0 and len(calls) == count
        with session() as db:
            stored = db.get(SecretReference, reference_id)
            assert stored.revoked_at is not None and (bytes(stored.nonce), bytes(stored.ciphertext)) == original
            rows = db.execute(text(f'SELECT content, metadata_content FROM {schema}.design_checkpoints')).all()
            writes = db.execute(text(f'SELECT content FROM {schema}.design_checkpoint_writes')).scalars().all()
            payloads = [bytes(value) for item in rows for value in item] + [bytes(value) for value in writes]
            assert rows
            for raw in payloads:
                assert SENTINEL.encode() not in raw and reference_id.encode() not in raw
        for call in calls:
            assert SENTINEL not in json.dumps(call) and reference_id not in json.dumps(call)
        print(json.dumps({'level': 'L1 HTTP / real PostgreSQL', 'passed': True,
            'checks': ['seal once', 'open without bootstrap', 'scope and revoke deny',
                'transient retry with one repair charge', 'API and checkpoint sentinel'], 'real_model_L2': 'not claimed'}))
    del application.app.state.model_profiles


if __name__ == '__main__':
    main()
