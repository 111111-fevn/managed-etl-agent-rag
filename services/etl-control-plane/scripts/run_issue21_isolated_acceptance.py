"""Own Vault + own identity acceptance; mount only one authorized connector secret file."""
import argparse
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]

def docker(*args):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, encoding='utf-8')
    if result.returncode:
        raise RuntimeError('Docker operation failed: ' + args[0])
    return result.stdout.strip()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--env-file', required=True, type=Path)
    parser.add_argument('--connector-secrets', required=True, type=Path)
    parser.add_argument('--connector-resources', required=True, type=Path)
    parser.add_argument('--network', default='etl-agent_default')
    args = parser.parse_args()
    output = ROOT / '.runtime' / 'issue21-isolated'
    output.mkdir(parents=True, exist_ok=True)
    # Reset this exact owned report before reading potentially missing/broken inputs.
    (output / 'verification.json').unlink(missing_ok=True)
    config = dict(line.split('=', 1) for line in args.env_file.read_text(encoding='utf-8').splitlines() if '=' in line)
    # Do not inherit another deployment's signing/encryption identity or runtime mount.
    environment = {key: config[key] for key in ('DATABASE_URL', 'REDIS_URL')}
    name = 'etl-issue21-vault-' + uuid4().hex[:12]
    environment.update(VAULT_ADDR='http://' + name + ':8200', VAULT_ALLOW_INSECURE_HTTP='true',
        VAULT_TOKEN=secrets.token_urlsafe(32), PYTHONPATH='/work/backend:/work/scripts',
        CONNECTOR_RESOURCES_FILE='/connector/resources.json', PYTHONDONTWRITEBYTECODE='1')
    resources = json.loads(args.connector_resources.read_text(encoding='utf-8'))
    resources = {'acceptance-mysql': resources['acceptance-mysql']}
    resources['acceptance-mysql']['host'] = 'etl-connector-mysql'
    with tempfile.TemporaryDirectory(prefix='issue21-owned-') as directory:
        private = Path(directory)
        runner_env = private / 'runner.env'
        runner_env.write_text(''.join(k + '=' + v + '\n' for k, v in environment.items()), encoding='utf-8')
        vault_env = private / 'vault.env'
        vault_env.write_text('VAULT_DEV_ROOT_TOKEN_ID=' + environment['VAULT_TOKEN'] + '\n', encoding='utf-8')
        whitelist = private / 'resources.json'
        whitelist.write_text(json.dumps(resources), encoding='utf-8')
        created = False
        try:
            docker('run', '-d', '--name', name, '--network', args.network, '--log-driver', 'none',
                '--env-file', str(vault_env), 'hashicorp/vault:1.18.3', 'server', '-dev', '-dev-listen-address=0.0.0.0:8200')
            created = True
            for _ in range(50):
                status = subprocess.run(['docker', 'exec', name, 'vault', 'status', '-address=http://127.0.0.1:8200'], capture_output=True)
                if status.returncode == 0: break
                time.sleep(.2)
            else: raise RuntimeError('Own Vault not ready')
            # The verifier has no /run/identity mount. Its private keys are fresh in memory.
            result = subprocess.run(['docker', 'run', '--rm', '--network', args.network,
                '--env-file', str(runner_env), '-v', str(ROOT / 'backend') + ':/work/backend:ro',
                '-v', str(ROOT / 'scripts') + ':/work/scripts:ro',
                '-v', str(args.connector_secrets.resolve()) + ':/connector/secrets.json:ro',
                '-v', str(whitelist) + ':/connector/resources.json:ro', '-v', str(output) + ':/output',
                '-w', '/work', 'etl-agent-issue18-test:latest', 'python', 'scripts/verify_issue21_isolated.py'],
                capture_output=True, text=True, encoding='utf-8')
            if result.returncode:
                raise RuntimeError('Verifier failed; no successful report published')
            try:
                report = json.loads(result.stdout)
            except ValueError:
                raise RuntimeError('Verifier report is not valid JSON') from None
            if not isinstance(report, dict) or 'failed' in report:
                raise RuntimeError('Verifier report is not successful')
            required = ('real_vault', 'own_identity', 'vault_acl_denied', 'pinned_version_not_latest',
                'deleted_version_denied', 'token_file_renewal_observed', 'real_connection_refusal',
                'api_and_evidence_plaintext_scan', 'log_plaintext_scan', 'persisted_artifact_plaintext_scan',
                'persisted_raw_plaintext_scan', 'broker_plaintext_scan')
            passed = report.get('passed')
            if (any(report.get(key) is not True for key in required)
                    or report.get('standard_profile') != 'vault'
                    or report.get('public_data_cloned') is not False
                    or report.get('private_identity_mount') is not False
                    or not isinstance(passed, list) or len(passed) != 2
                    or not all(isinstance(item, str) for item in passed)
                    or not all(any(item.startswith(profile + ': ') for item in passed) for profile in ('encrypted', 'vault'))):
                raise RuntimeError('Verifier success evidence is incomplete')
            counts = report.get('counts')
            if (not isinstance(counts, dict) or counts.get('schemas') != 2 or counts.get('schemas_removed') != 2
                    or counts.get('queues_removed') != 1 or counts.get('broker_messages') != 1
                    or counts.get('evidence_artifacts') != 2 or type(counts.get('own_sessions_removed')) is not int
                    or counts['own_sessions_removed'] < 12
                    or counts.get('failed_response_sessions_tracked') != 2
                    or counts.get('raw_binary_negative_checks') != 2
                    or any(type(counts.get(key)) is not int or counts[key] < 1 for key in
                        ('persisted_blob_fields', 'persisted_blob_bytes', 'persisted_raw_bytes'))):
                raise RuntimeError('Verifier cleanup evidence is incomplete')
        finally:
            if created:
                docker('rm', '-f', name)
                if docker('ps', '-a', '--filter', 'name=^/' + name + '$', '--format', '{{.Names}}'):
                    raise RuntimeError('Own Vault still exists after removal')
    assert not private.exists(), 'own temporary credential directory was not removed'
    report.update(own_vault_removed=True, own_vault_absence_observed=True, own_temporary_files_removed=True,
        mount_scope='backend+scripts+exact_connector_files+owned_output')
    (output / 'verification.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))

if __name__ == '__main__':
    main()
