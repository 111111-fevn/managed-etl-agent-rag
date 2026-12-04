"""Verify the public resolved Compose contract without printing deployment values."""
import argparse
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit, unquote

ROOT = Path(__file__).resolve().parents[1]
PROFILE_KEYS = ('SECRET_PROFILE', 'VAULT_ADDR', 'VAULT_TOKEN_FILE', 'VAULT_TOKEN', 'VAULT_KV_MOUNT', 'VAULT_KV_PREFIX', 'VAULT_CACERT', 'VAULT_TIMEOUT_SECONDS', 'VAULT_ALLOW_INSECURE_HTTP')

def run_config(files, environment, env_file=None, quiet=False):
    args = ['docker', 'compose']
    if env_file:
        args += ['--env-file', str(env_file)]
    for file in files:
        args += ['-f', str(ROOT / file)]
    args += ['config', '--quiet'] if quiet else ['config', '--format', 'json']
    result = subprocess.run(args, cwd=ROOT, env=environment, capture_output=True, text=True, encoding='utf-8')
    if result.returncode:
        raise AssertionError('Compose configuration rejected; resolved values and diagnostics withheld')
    return None if quiet else json.loads(result.stdout)

def contract():
    environment = os.environ.copy()
    for key in PROFILE_KEYS + ('SECRET_MASTER_KEY',):
        environment.pop(key, None)
    environment.update(POSTGRES_PASSWORD='compose-validation-only', EVIDENCE_SIGNING_KEY='compose-validation-only', COMMAND_PUBLIC_KEY='compose-validation-only')
    default = run_config(['compose.yaml'], environment)
    assert default['services']['api']['environment']['SECRET_PROFILE'] == 'encrypted', 'default Profile must remain encrypted'
    selected = dict(zip(PROFILE_KEYS, ('vault-kvv2', 'https://vault.example.invalid:8200', '/run/vault/token', '', 'deployment-kv', 'test-profile', '/run/vault/ca.pem', '4', 'false')))
    environment.update(selected)
    for files, services in ((['compose.yaml'], ('api',)), (['compose.l1.yaml'], ('api', 'worker', 'publisher')), (['compose.yaml', 'compose.l1.yaml'], ('api', 'worker', 'publisher'))):
        config = run_config(files, environment)
        for name in services:
            service = config['services'][name]
            for key in PROFILE_KEYS:
                assert service['environment'].get(key) == selected[key], f'{name} must receive {key} consistently'
            assert any(v.get('target') == '/run/vault' and v.get('read_only') for v in service.get('volumes', [])), f'{name} must mount Vault files read-only'
    return {'default_encrypted': True, 'vault_profile_consistent_across_processes': True, 'vault_files_readonly': True}

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--env-file', type=Path)
    args = parser.parse_args()
    report = contract()
    if args.env_file:
        environment = os.environ.copy()
        values = dict(line.split('=', 1) for line in args.env_file.read_text(encoding='utf-8').splitlines() if line and not line.startswith('#') and '=' in line)
        if 'POSTGRES_PASSWORD' not in values and 'DATABASE_URL' in values:
            environment['POSTGRES_PASSWORD'] = unquote(urlsplit(values['DATABASE_URL']).password or '')
        environment.setdefault('COMMAND_PUBLIC_KEY', 'compose-validation-only')
        for files in (['compose.yaml'], ['compose.l1.yaml'], ['compose.yaml', 'compose.l1.yaml']):
            run_config(files, environment, args.env_file, quiet=True)
        report['deployment_env_quiet_config'] = True
    print(json.dumps(report))

if __name__ == '__main__':
    main()
