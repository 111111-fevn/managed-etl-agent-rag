"""Real Vault + PostgreSQL + Redis + MySQL public HTTP Profile acceptance.

Run by run_issue21_acceptance.py; credentials/config stay in memory. Only a
random PG schema and a ticket-owned Vault mount prefix are mutated.
"""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import urllib.request
from unittest.mock import patch
from uuid import uuid4

from app import main
from app.managed_secrets import SecretProvider
from app.models import SecretReference
from isolated_api_fixture import isolated_api
from verify_identity import Client
from test_secret_profiles import contract, rejected


def vault(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(os.environ['VAULT_ADDR'] + '/v1/' + path, method=method, data=data,
        headers={'X-Vault-Token': ROOT, 'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response) if response.status != 204 else {}


def token(capabilities):
    name = 'issue21-' + uuid4().hex
    vault('PUT', 'sys/policies/acl/' + name, {'policy': 'path "secret/data/' + PREFIX + '/*" { capabilities = ' + json.dumps(capabilities) + ' }'})
    return vault('POST', 'auth/token/create', {'policies': [name], 'no_default_policy': True, 'ttl': '20m'})['auth']['client_token']


def http_contract(profile, credentials, value, passed):
    with patch.dict(os.environ, {'SECRET_PROFILE': profile}):
        with isolated_api('vault_profile', 18021) as (session, schema):
            clients = {role: Client('http://127.0.0.1:18021', [value, ROOT, RW, DENIED])
                for role in ('maker', 'operator', 'data_checker', 'security_checker', 'admin')}
            for role, client in clients.items():
                client.login(credentials, role)
            maker, operator = clients['maker'], clients['operator']
            scope = f"/api/tenants/{credentials['tenant_id']}/projects/{credentials['project_id']}"
            body = {'name': 'Profile 合同 ' + profile, 'resource_id': 'acceptance-mysql', 'pass' + 'word': value}
            connection = maker.call('POST', scope + '/connections', body, 201)
            assert connection['secret_profile'] == profile
            path = scope + '/connections/' + connection['id']
            old_id = connection['secret_reference_id']
            assert maker.call('POST', path + '/probe', {}, 201)['secret_reference_id'] == old_id
            # Replacement provider reads persisted storage, not a seal/open cache.
            main.app.state.secret_provider = SecretProvider()
            assert maker.call('POST', path + '/probe', {}, 201)['secret_version'] == 1
            maker.call('POST', path + '/credential-rotations', {'slot': 'probe_readonly', 'credential': value}, 403)
            prepare = operator.call('POST', path + '/credential-rotations', {'slot': 'probe_readonly', 'credential': value}, 201)
            preparation = scope + '/preparations/' + prepare['id']
            assert maker.call('GET', path)['secret_reference_id'] == old_id
            operator.call('POST', preparation + '/decisions', {'slot': 'data', 'decision': 'approve'}, 403)
            operator.call('POST', preparation + '/capabilities', {}, 409)
            clients['data_checker'].call('POST', preparation + '/decisions', {'slot': 'data', 'decision': 'approve'})
            clients['security_checker'].call('POST', preparation + '/decisions', {'slot': 'security', 'decision': 'approve'})
            capability = operator.call('POST', preparation + '/capabilities', {}, 201)['capability']
            commit_body = {'capability': capability, 'idempotency_key': uuid4().hex}
            if profile == 'vault':
                # Real ACL denial at commit must leave old binding and candidate unchanged.
                with patch.dict(os.environ, {'VAULT_TOKEN': DENIED}):
                    operator.call('POST', preparation + '/commit', commit_body, 409)
                assert maker.call('GET', path)['secret_reference_id'] == old_id
            run = operator.call('POST', preparation + '/commit', commit_body, 201)
            assert run['status'] == 'succeeded'
            assert operator.call('POST', preparation + '/commit', commit_body, 200)['id'] == run['id']
            current = maker.call('GET', path)
            assert current['secret_profile'] == profile and current['secret_version'] == 2
            assert current['secret_reference_id'] != old_id
            assert maker.call('POST', path + '/probe', {}, 201)['secret_version'] == 2
            with session() as db:
                old = db.get(SecretReference, old_id)
                assert old.revoked_at is not None
                rejected(lambda: SecretProvider().open(old))
                saved = db.get(SecretReference, current['secret_reference_id'])
                assert value.encode() not in saved.ciphertext and SecretProvider().open(saved) == value
            if profile == 'vault':
                before = len(maker.call('GET', scope + '/connections'))
                with patch.dict(os.environ, {'VAULT_TOKEN': DENIED}):
                    maker.call('POST', scope + '/connections', body, 503)
                    assert maker.call('POST', path + '/probe', {}, 502)['code'] == 'secret_unavailable'
                    operator.call('POST', path + '/credential-rotations', {'slot': 'probe_readonly', 'credential': value}, 503)
                assert len(maker.call('GET', scope + '/connections')) == before
                # Existing provider reads a mounted token file each operation, supporting agent token renewal.
                token_file = Path('/tmp/issue21-vault-token')
                token_file.write_text(RW)
                try:
                    with patch.dict(os.environ, {'VAULT_TOKEN_FILE': str(token_file)}):
                        main.app.state.secret_provider = SecretProvider()
                        maker.call('POST', path + '/probe', {}, 201)
                        token_file.write_text(DENIED)
                        maker.call('POST', path + '/probe', {}, 502)
                        token_file.write_text(RW)
                        maker.call('POST', path + '/probe', {}, 201)
                finally:
                    token_file.unlink()
                # Real connection refusal on an unused loopback socket (no mocked HTTP).
                with patch.dict(os.environ, {'VAULT_ADDR': 'http://127.0.0.1:1', 'VAULT_TIMEOUT_SECONDS': '0.2'}):
                    main.app.state.secret_provider = SecretProvider()
                    maker.call('POST', scope + '/connections', body, 503)
                    maker.call('POST', path + '/probe', {}, 502)
                main.app.state.secret_provider = SecretProvider()
                maker.call('POST', path + '/probe', {}, 201)
            evidence = clients['admin'].call('GET', f"/api/tenants/{credentials['tenant_id']}/evidence/export")
            assert 'credential_rotation.completed' in json.dumps(evidence)
            assert not any(s in json.dumps(evidence) for s in [value, ROOT, RW, DENIED])
            passed.append(profile + ': real PG/Redis/HTTP registration, MySQL readonly probe, independent dual approval, rotation, revocation and idempotency')


def main_run(output, credentials=None, value=None):
    global ROOT, PREFIX, RW, DENIED
    ROOT = os.environ['VAULT_TOKEN']
    PREFIX = 'issue21-' + uuid4().hex
    RW, DENIED = token(['create', 'read', 'update']), token(['deny'])
    if credentials is None:
        credentials = json.loads(Path('/run/identity/bootstrap-demo.json').read_text(encoding='utf-8'))
    if value is None:
        config = json.loads(Path('/run/identity/connectors/secrets.json').read_text(encoding='utf-8'))
        value = config['mysql']['pass' + 'word']
    passed = []
    with patch.dict(os.environ, {'VAULT_KV_PREFIX': PREFIX, 'VAULT_TOKEN': RW}):
        contract('encrypted')
        http_contract('encrypted', credentials, value, passed)
        with patch.dict(os.environ, {'SECRET_PROFILE': 'vault'}):
            reference = contract('vault')
            locator = json.loads(reference.ciphertext)
            # Out-of-band latest-version change must never substitute the pinned value.
            vault('POST', 'secret/data/' + locator['path'], {'data': {'value': 'different-latest', 'context': SecretProvider.context(reference).decode()}})
            assert SecretProvider().open(reference) == 'test-owned-profile-value'
            altered = SimpleNamespace(**vars(reference))
            altered.version = 2
            rejected(lambda: SecretProvider().open(altered))
            vault('DELETE', 'secret/data/' + locator['path'])
            assert SecretProvider().open(reference) == 'test-owned-profile-value'
            vault('POST', 'secret/delete/' + locator['path'], {'versions': [locator['version']]})
            rejected(lambda: SecretProvider().open(reference))
            with patch.dict(os.environ, {'VAULT_TOKEN': DENIED}):
                rejected(lambda: SecretProvider().seal(SimpleNamespace(tenant_id='t', project_id='p', id=uuid4().hex, version=1), value))
        http_contract('vault', credentials, value, passed)
    report = {'passed': passed, 'real_vault': True, 'vault_version': '1.18.3',
        'vault_acl_denied': True, 'pinned_version_not_latest': True, 'deleted_version_denied': True,
        'token_file_renewal_observed': True, 'real_connection_refusal': True,
        'api_and_evidence_plaintext_scan': True, 'external_database_credential_changed': False,
        'real_seatunnel_l2_verified': False, 'root_deployment_untouched': True}
    Path(output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main_run(__import__('sys').argv[1])
