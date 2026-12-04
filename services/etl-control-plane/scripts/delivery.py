"""Small operator entry point for the isolated fixed-version Linux delivery."""
import argparse
import os
from pathlib import Path
import runpy
import secrets
import subprocess

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ['docker', 'compose', '--project-name', 'etl-delivery', '-f', str(ROOT / 'compose.delivery.yaml')]


def compose(*args):
    subprocess.run([*COMPOSE, *args], cwd=ROOT, check=True)


def init():
    runpy.run_path(str(ROOT / 'scripts/init_local.py'))
    env = ROOT / '.env'
    values = dict(line.split('=', 1) for line in env.read_text(encoding='utf-8').splitlines()
                  if line and not line.startswith('#') and '=' in line)
    for name in ('MYSQL_ROOT_PASSWORD', 'REAL_INGRESS_HMAC_KEY'):
        if name not in values:
            with env.open('a', encoding='utf-8') as handle:
                handle.write(name + '=' + secrets.token_urlsafe(32) + '\n')
    # Derive public verification material in the backend image, without printing the seed.
    if 'COMMAND_PUBLIC_KEY' not in values:
        compose('build', 'api')
        command = [*COMPOSE, 'run', '--rm', '--no-deps', '-T', 'api', 'python', '-c',
                   'from app.evidence_signing import EvidenceSigner; print(EvidenceSigner().public["public_key"])']
        values['COMMAND_PUBLIC_KEY'] = subprocess.check_output(command, cwd=ROOT, text=True).strip()
        with env.open('a', encoding='utf-8') as handle:
            handle.write('\nCOMMAND_PUBLIC_KEY=' + values['COMMAND_PUBLIC_KEY'] + '\n')
    os.chmod(env, 0o600)
    (ROOT / '.runtime/real').mkdir(exist_ok=True, mode=0o700)
    (ROOT / '.runtime/vault').mkdir(exist_ok=True, mode=0o700)
    print('交付配置已初始化；现有密钥与资源策略保留。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['init', 'up', 'bootstrap', 'health', 'seed', 'reset'])
    parser.add_argument('--confirm', help='reset requires etl-delivery; deletes only this project data volumes')
    parser.add_argument('--invalid-percent', type=int, choices=[5, 30], default=5)
    args = parser.parse_args()
    if args.action == 'init':
        init()
    elif args.action == 'up':
        compose('up', '-d', '--build', '--wait', '--wait-timeout', '600')
    elif args.action == 'bootstrap':
        compose('exec', '-T', 'api', 'python', '-m', 'app.bootstrap')
    elif args.action == 'health':
        compose('ps')
        compose('exec', '-T', 'api', 'python', '-c',
                'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8000/api/health").read().decode())')
        compose('exec', '-T', 'mysql', 'sh', '-c',
                'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot etl_demo -e "SELECT COUNT(*) AS users FROM users; SELECT COUNT(*) AS orders, SUM(amount_cents<0) AS invalid_orders FROM orders"')
        compose('exec', '-T', 'seatunnel', 'curl', '-fsS', 'http://127.0.0.1:8080/overview')
        compose('exec', '-T', 'worker', 'celery', '-A', 'app.celery_app:celery', 'inspect', 'ping', '--timeout=5')
        compose('exec', '-T', 'schedule-worker', 'celery', '-A', 'app.schedule_runtime:celery', 'inspect', 'ping', '--timeout=5')
    elif args.action == 'seed':
        count = args.invalid_percent * 10
        compose('exec', '-T', 'mysql', 'sh', '-c',
                'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot etl_demo -e '
                + "'UPDATE orders SET amount_cents=IF(order_id<=" + str(count) + ",-1000,10000), updated_at=updated_at+1; UPDATE users SET updated_at=updated_at+1 WHERE user_id=1; SELECT COUNT(*) AS orders, SUM(amount_cents<0) AS invalid_orders FROM orders;'" )
    elif args.action == 'reset':
        if args.confirm != 'etl-delivery':
            parser.error('数据复位会删除 etl-delivery 全部持久化卷；传 --confirm etl-delivery')
        # Compose resolves exact project-owned volumes; no host directory deletion or other project changes.
        compose('down', '--volumes', '--remove-orphans')
        print('etl-delivery 数据卷已清除；.env、私有凭据、证据文件仍保留。重新 up / bootstrap / seed。')


if __name__ == '__main__':
    main()
