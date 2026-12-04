"""Launch a ticket-owned Vault and disposable acceptance container; never restart shared services."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def docker(*args, capture=True):
    result = subprocess.run(['docker', *args], capture_output=capture, text=True, encoding='utf-8')
    if result.returncode:
        raise RuntimeError('Docker operation failed: ' + args[0])
    return result.stdout.strip() if capture else None


def main():
    info = json.loads(docker('inspect', os.environ.get('ISSUE21_BASE_API', 'etl-agent-api-1')))[0]
    network = next(iter(info['NetworkSettings']['Networks']))
    runtime = next(m['Source'] for m in info['Mounts'] if m['Destination'] == '/run/identity')
    environment = dict(item.split('=', 1) for item in info['Config']['Env'])
    name = 'etl-issue21-vault-' + uuid4().hex[:12]
    environment.update(VAULT_ADDR='http://' + name + ':8200', VAULT_ALLOW_INSECURE_HTTP='true',
        VAULT_TOKEN=secrets.token_urlsafe(32), PYTHONPATH='/work/backend:/work/scripts')
    output = ROOT / '.runtime' / 'issue21'
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='issue21-') as directory:
        env_file = Path(directory) / 'runner.env'
        env_file.write_text(''.join(k + '=' + v + '\n' for k, v in environment.items()), encoding='utf-8')
        vault_file = Path(directory) / 'vault.env'
        vault_file.write_text('VAULT_DEV_ROOT_TOKEN_ID=' + environment['VAULT_TOKEN'] + '\n', encoding='utf-8')
        created = False
        try:
            docker('run', '-d', '--name', name, '--network', network, '--log-driver', 'none',
                '--env-file', str(vault_file), 'hashicorp/vault:1.18.3', 'server', '-dev', '-dev-listen-address=0.0.0.0:8200')
            created = True
            # Bounded readiness check of this newly-created service only.
            for _ in range(30):
                result = subprocess.run(['docker', 'exec', name, 'vault', 'status', '-address=http://127.0.0.1:8200'], capture_output=True)
                if result.returncode == 0:
                    break
                time.sleep(.2)
            else:
                raise RuntimeError('Ticket-owned Vault did not become ready')
            result = subprocess.run(['docker', 'run', '--rm', '--network', network,
                '--env-file', str(env_file), '-v', str(ROOT) + ':/work:ro',
                '-v', runtime + ':/run/identity:ro', '-v', str(output) + ':/output',
                '-w', '/work', info['Image'], 'python', 'scripts/verify_vault_profile.py', '/output/verification.json'],
                capture_output=True, text=True, encoding='utf-8')
            combined = result.stdout + result.stderr
            # Scrub deployment values as a second guard before showing diagnostics.
            for key, value in environment.items():
                if any(word in key for word in ('TOKEN', 'KEY', 'PASSWORD', 'DATABASE_URL', 'REDIS_URL')) and value:
                    combined = combined.replace(value, '<redacted>')
            print(combined)
            if result.returncode:
                raise SystemExit(result.returncode)
        finally:
            if created:
                # Exact name returned from this invocation; never select shared containers.
                docker('rm', '-f', name)


if __name__ == '__main__':
    main()
