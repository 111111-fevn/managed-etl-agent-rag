"""V19 public HTTP + real PostgreSQL contract; disposable schema only.

The scheduler service is the Celery task's public application seam. No mocks,
private-function assertions, execution engine submission or production writes.
"""
import json
import os
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select

from app import main
from app.execution import ExecutionRun, ManagedCommand, Outbox
from isolated_api_fixture import isolated_api
from verify_identity import Client


def verify_beat(session, schema, maker, scope, version):
    """Actual Beat -> Redis -> separate Celery worker -> PG -> public HTTP."""
    queue = 'v19_' + uuid.uuid4().hex
    env = dict(os.environ, PGOPTIONS='-csearch_path=' + schema,
               CELERY_SCHEDULE_QUEUE=queue)
    processes = []
    with tempfile.TemporaryDirectory(prefix='v19-beat-') as directory:
        with open(directory + '/process.log', 'w+') as log:
            try:
                worker = subprocess.Popen(['celery', '-A', 'app.schedule_runtime:celery', 'worker', '-P', 'solo',
                    '-Q', queue, '--loglevel=WARNING', '--without-gossip', '--without-mingle'],
                    env=env, stdout=log, stderr=log)
                processes.append(worker)
                beat = subprocess.Popen(['celery', '-A', 'app.schedule_runtime:celery', 'beat', '--loglevel=WARNING',
                    '--schedule', directory + '/beat-state'], env=env, stdout=log, stderr=log)
                processes.append(beat)
                scheduled = maker.call('POST', scope + '/schedules', {'version_id': version, 'tool': 'pipeline.publish',
                    'interval_seconds': 60, 'start_at': (datetime.now(timezone.utc) - timedelta(seconds=55)).isoformat()}, 201)
                path = scope + '/schedules/' + scheduled['id']
                deadline = time.monotonic() + 40
                observed = []
                while time.monotonic() < deadline:
                    assert worker.poll() is None and beat.poll() is None, 'scheduler process exited'
                    observed = maker.call('GET', path + '/triggers')
                    if len(observed) >= 2:
                        break
                    time.sleep(.25)
                if not observed:
                    log.flush(); log.seek(0)
                    print(log.read()[-7000:])
                assert len(observed) == 2 and all(row['state'] == 'prepared' for row in observed), observed
                assert len({row['preparation_id'] for row in observed}) == 2
                for row in observed:
                    prep = maker.call('GET', scope + '/preparations/' + row['preparation_id'])
                    assert prep['decisions'] == [] and prep['validation']['state'] == 'pending'
                # Restart Beat with persisted clock state; explicit duplicate broker
                # deliveries use the same production task and durable PG cursor.
                beat.terminate()
                beat.wait(timeout=10)
                processes.remove(beat)
                restarted = subprocess.Popen(['celery', '-A', 'app.schedule_runtime:celery', 'beat', '--loglevel=WARNING',
                    '--schedule', directory + '/beat-state'], env=env, stdout=log, stderr=log)
                processes.append(restarted)
                from celery import Celery
                sender = Celery('v19', broker=os.environ['REDIS_URL'])
                for _ in range(3):
                    sender.send_task('etl.prepare_schedules', queue=queue)
                # Queue barrier: a real Celery ping serviced by the isolated worker
                # after duplicate wakes, without using eager mode or mocked broker.
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if sender.control.ping(timeout=.5):
                        break
                assert len(maker.call('GET', path + '/triggers')) == 2
                maker.call('PATCH', path, {'expected_revision': 1, 'enabled': False})
                print(json.dumps({'passed': ['real Celery Beat -> Redis -> isolated worker -> two independent pending Preparations',
                    'Beat restart and duplicate broker wakes retain occurrence identity'], 'queue': queue}))
            finally:
                for process in processes:
                    process.terminate()
                for process in processes:
                    process.wait(timeout=10)
                import redis
                broker = redis.Redis.from_url(os.environ['REDIS_URL'])
                broker.delete(queue, '_kombu.binding.' + queue)


def run():
    with isolated_api('v19', 18019) as (session, schema):
        credentials = json.loads(Path('/run/identity/bootstrap-demo.json').read_text())
        maker, data, security, operator = [Client('http://127.0.0.1:18019', []) for _ in range(4)]
        for client, role in zip((maker, data, security, operator), ('maker', 'data_checker', 'security_checker', 'operator')):
            client.login(credentials, role)
        scope = f"/api/tenants/{credentials['tenant_id']}/projects/{credentials['project_id']}"
        auditor = Client('http://127.0.0.1:18019', [])
        auditor.login(credentials, 'auditor')
        previous = maker.call('GET', scope + '/versions')[0]
        old = maker.call('GET', scope + '/versions/' + previous['id'])
        plan = old['frozen']['normalized_plan']
        for side in ('source', 'target'):
            profile = maker.call('POST', scope + '/connections/' + plan[side]['connection_id'] + '/probe', {}, 201)
            plan[side]['profile_id'] = profile['id']
        candidate = maker.call('POST', scope + '/studio/candidates', {'name': 'V19 独立调度验收', 'plan': plan}, 201)
        version = maker.call('POST', scope + '/versions', {'candidate_id': candidate['id'], 'expected_revision': candidate['revision']}, 201)['id']
        start = datetime.now(timezone.utc) - timedelta(seconds=2)
        payload = {'version_id': version, 'tool': 'pipeline.publish', 'interval_seconds': 60,
                   'start_at': start.isoformat()}
        operator.call('POST', scope + '/schedules', payload, 403)
        schedule = maker.call('POST', scope + '/schedules', payload, 201)
        assert schedule['revision'] == 1 and schedule['enabled']
        from app.schedules import dispatch_due
        def tick(now):
            return dispatch_due(session, main.app.state.connector_policy, main.app.state.secret_provider, now=now)
        with session() as db:
            counts = [db.scalar(select(func.count()).select_from(model)) for model in (ExecutionRun, ManagedCommand, Outbox)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(tick, (start + timedelta(seconds=3),) * 2))
        path = scope + '/schedules/' + schedule['id']
        first = maker.call('GET', path + '/triggers')
        assert len(first) == 1 and first[0]['state'] == 'prepared', (first, [e['facts'].get('reason') for e in auditor.call('GET', scope + '/evidence')['events'] if e['action'] == 'preparation.create_denied'])
        prep1 = maker.call('GET', scope + '/preparations/' + first[0]['preparation_id'])
        assert prep1['decisions'] == [] and prep1['validation']['state'] == 'pending'
        assert prep1['frozen']['schedule_trigger']['revision'] == 1
        for client, slot in ((data, 'data'), (security, 'security')):
            client.call('POST', scope + '/preparations/' + prep1['id'] + '/decisions', {'slot': slot, 'decision': 'approve'})
        tick(start + timedelta(seconds=61))
        triggers = maker.call('GET', path + '/triggers')
        assert len(triggers) == 2
        second = next(row for row in triggers if row['preparation_id'] != prep1['id'])
        prep2 = maker.call('GET', scope + '/preparations/' + second['preparation_id'])
        assert prep2['decisions'] == [] and prep2['validation']['state'] == 'pending'
        operator.call('POST', scope + '/preparations/' + prep2['id'] + '/capabilities', {}, 409)
        changed = maker.call('PATCH', path, {'expected_revision': 1, 'enabled': False})
        assert changed['revision'] == 2
        cursor = changed['next_due_at']
        maker.call('PATCH', path, {'expected_revision': 2, 'enabled': True}, 422)
        unchanged = maker.call('GET', scope + '/schedules')
        paused = next(item for item in unchanged if item['id'] == schedule['id'])
        assert not paused['enabled'] and paused['next_due_at'] == cursor
        maker.call('PATCH', path, {'expected_revision': 1, 'enabled': True}, 409)
        assert maker.call('GET', scope + '/preparations/' + prep1['id'])['validation']['state'] == 'invalidated'
        operator.call('POST', scope + '/preparations/' + prep1['id'] + '/capabilities', {}, 409)
        tick(start + timedelta(seconds=121))
        assert len(maker.call('GET', path + '/triggers')) == 2
        with session() as db:
            assert counts == [db.scalar(select(func.count()).select_from(model)) for model in (ExecutionRun, ManagedCommand, Outbox)]
        verify_beat(session, schema, maker, scope, version)
        print(json.dumps({'passed': ['Maker-only schedules; CAS revision', 'real PG concurrent duplicate tick creates one Preparation',
            'next occurrence gets distinct Preparation with zero inherited approvals', 'Beat seam creates no run/command/outbox',
            'pause/revision invalidates old approved trigger; no capability; disabled schedule stops'], 'schema': schema}))


if __name__ == '__main__':
    run()
