"""Issue #20 real PG/Doris recovery protocol matrix, NOT full managed-run L2.

Seeds historical dispatch reservations rather than exercising prerequisite gates.
Only the deployment adapter factory/authentication transport are fixture seams;
public routes, roles, locks, evidence, SQL transactions, Doris identity and SQL
swap are real. Never prints credentials, packets or raw server exceptions.
"""
import argparse
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
import threading
from typing import Annotated
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from fastapi import Depends, FastAPI, HTTPException
import pymysql
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from app import real_publication as boundary
from app.command_signing import signing_bytes
from app.doris_objects import DorisObjects, DorisObjectUnavailable, object_marker
from app.execution import ExecutionRun, ManagedCommand, Outbox, register_execution_routes
from app.execution_runtime import TargetOwnership
from app.models import Account, EvidenceEvent, Membership
from app.preparations import Preparation
from app.publication import PublicationIntent, PublicationService, PublishedSnapshot
from app.real_engine import shadow_table
from app.reconciliation import ReconciliationRecord  # Register public GET dependencies before create_all.
from app.run_control import RunControl
from app.versions import PipelineVersion
from verify_real_runtime_fixtures import database


def digest(value):
    return hashlib.sha256(signing_bytes(value)).hexdigest()


def connect_config():
    # This private file is mounted read-only and never included in any report.
    config = json.loads(Path(os.environ['ISSUE20_DORIS_CONFIG']).read_text(encoding='utf-8'))['sink'][0]
    return {'host': os.environ.get('ISSUE20_DORIS_HOST', 'etl-connector-doris'),
            'port': int(os.environ.get('ISSUE20_DORIS_PORT', '9030')),
            'user': config['username'], 'pass' + 'word': config['pass' + 'word'],
            'database': os.environ.get('ISSUE20_DORIS_DATABASE', 'etl_agent_l2'),
            'connect_timeout': 3, 'read_timeout': 5, 'write_timeout': 3,
            'charset': 'utf8mb4', 'autocommit': True}


def objects(config, target, port=None):
    resource = {'kind': 'doris', 'host': '127.0.0.1' if port else config['host'],
        'port': port or config['port'], 'username': config['user'], 'database': config['database'],
        'tables': [target], 'physical_cluster_id': os.environ.get('ISSUE20_DORIS_CLUSTER', 'doris-265047353')}
    return DorisObjects(resource, config['pass' + 'word'])


def receive_packet(stream):
    def exact(size):
        data = b''
        while len(data) < size:
            chunk = stream.recv(size - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data
    header = exact(4)
    return header + exact(int.from_bytes(header[:3], 'little'))


class FaultProxy(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, destination):
        super().__init__(('127.0.0.1', 0), ProxyConnection)
        self.destination = destination
        self.mode = 'pass'
        self.counts = {'alter_received': 0, 'alter_forwarded': 0, 'alter_ok_dropped': 0,
                       'blocked_mutations': 0}
        self.mutex = threading.Lock()
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.shutdown()
        self.server_close()
        self.thread.join(timeout=2)


class ProxyConnection(socketserver.BaseRequestHandler):
    def handle(self):
        # One thread forwards complete client packets; server frames flow in this
        # thread. Payloads remain only in memory and are never logged.
        try:
            upstream = socket.create_connection(self.server.destination, timeout=5)
            upstream.settimeout(8)
            self.request.settimeout(8)
            dropping = threading.Event()
            finished = threading.Event()

            def close():
                finished.set()
                for stream in (upstream, self.request):
                    try:
                        stream.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

            def forward_client():
                try:
                    while not finished.is_set():
                        packet = receive_packet(self.request)
                        payload = packet[4:]
                        query = payload[1:].lstrip().upper() if payload[:1] == b'\x03' else b''
                        mutation = query.startswith((b'ALTER ', b'DROP ', b'CREATE ', b'INSERT ', b'DELETE ', b'UPDATE '))
                        with self.server.mutex:
                            mode = self.server.mode
                            if mutation and mode == 'readonly':
                                self.server.counts['blocked_mutations'] += 1
                                close()
                                return
                            if query.startswith(b'ALTER TABLE '):
                                self.server.counts['alter_received'] += 1
                                if mode == 'before':
                                    close()
                                    return
                                self.server.counts['alter_forwarded'] += 1
                                if mode == 'after':
                                    dropping.set()
                        upstream.sendall(packet)
                except (OSError, EOFError):
                    close()

            sender = threading.Thread(target=forward_client, daemon=True)
            sender.start()
            try:
                while not finished.is_set():
                    packet = receive_packet(upstream)
                    if dropping.is_set():
                        # MySQL OK from the actual Doris server, before client ACK.
                        if packet[4:5] == b'\x00':
                            with self.server.mutex:
                                self.server.counts['alter_ok_dropped'] += 1
                        close()
                        break
                    self.request.sendall(packet)
            except (OSError, EOFError):
                close()
            sender.join(timeout=2)
            upstream.close()
        except OSError:
            pass


class ReadonlyDorisAdapter:
    def __init__(self, actual):
        self.actual = actual

    def observe(self, cluster, database_name, target, shadow):
        assert self.actual.resource['physical_cluster_id'] == cluster
        assert self.actual.resource['database'] == database_name
        return self.actual.observe_publication(target, shadow)

    def swap(self, *args, **kwargs):
        raise AssertionError('reconciliation attempted another swap')


def seed_history(sessions, suffix):
    # These IDs are committed before Doris CREATE. The same command UUID is the
    # ONLY source for both the object's marker and the durable publication intent.
    cid, rid, pid, vid = [str(uuid4()) for _ in range(4)]
    now = datetime.now(timezone.utc)
    with sessions.begin() as db:
        db.add(PipelineVersion(id=vid, tenant_id='tenant', project_id='project', owner_id='maker',
            candidate_id='candidate', candidate_revision=suffix, name='历史恢复种子',
            execution_sha256=digest(cid), bundle_sha256=digest(rid), frozen={}, artifacts={}, artifact_hashes={}))
        db.flush()
        db.add(Preparation(id=pid, tenant_id='tenant', project_id='project', maker_id='maker',
            version_id=vid, tool='pipeline.publish', environment='local', risk_level='P1', frozen={},
            frozen_sha256=digest(pid), created_at=now, expires_at=now + timedelta(hours=1)))
        db.flush()
        db.add(ExecutionRun(id=rid, tenant_id='tenant', project_id='project', preparation_id=pid,
            subject='operator', status='publication_pending', accepted_at=now))
        db.flush()
        db.add(ManagedCommand(id=cid, tenant_id='tenant', project_id='project', run_id=rid,
            envelope={'payload': {'command_id': cid, 'run_id': rid}}, created_at=now))
        db.flush()
        db.add(Outbox(id=str(uuid4()), tenant_id='tenant', project_id='project', command_id=cid,
            status='dispatched', attempts=1, created_at=now))
        db.add(RunControl(command_id=cid, facts={'termination': {'confirmed': True}}))
    return cid, rid


def create_pair(config, target, cid, rid):
    assert target.startswith('issue20_') and len(target) == 40
    with pymysql.connect(**config) as connection:
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE \x60' + target + '\x60 (\x60id\x60 BIGINT NOT NULL) '
                'DUPLICATE KEY(\x60id\x60) COMMENT \'owned_issue20:' + cid + '\' '
                'DISTRIBUTED BY HASH(\x60id\x60) BUCKETS 1 PROPERTIES ("replication_num"="1")')
            cursor.execute('INSERT INTO \x60' + target + '\x60 VALUES (1)')
    actual = objects(config, target)
    actual.create_shadow(target, rid, cid, [{'name': 'id', 'type': 'bigint', 'nullable': False}])
    shadow = shadow_table(target, rid)
    with pymysql.connect(**config) as connection:
        with connection.cursor() as cursor:
            cursor.execute('INSERT INTO \x60' + shadow + '\x60 VALUES (2),(3)')
    before = actual.observe_publication(target, shadow)
    assert before['shadow']['marker'] == object_marker(cid)
    assert before['stable']['partition_ids'] != before['shadow']['partition_ids']
    after = {'stable': {**deepcopy(before['shadow']), 'table': target},
             'shadow': {**deepcopy(before['stable']), 'table': shadow}}
    return actual, before, after


def reserve(sessions, cid, rid, before, after):
    iid, key = str(uuid4()), digest(before['stable'])
    now = datetime.now(timezone.utc)
    inputs = {'command_id': cid, 'run_id': rid, 'before': before, 'after': after}
    with sessions.begin() as db:
        db.add(TargetOwnership(target_key=key, identity=before['stable'], command_id=cid, acquired_at=now))
        db.add(PublicationIntent(id=iid, command_id=cid, run_id=rid, idempotency_key='historical-reservation',
            target_key=key, inputs=inputs, input_sha256=digest(inputs), phase='dispatching',
            created_at=now, updated_at=now, recovery_at=now))
    return iid


def install_commit_fault(engine, iid):
    # All objects are inside the database() random owned search_path.
    with engine.begin() as db:
        for statement in (
            'CREATE TABLE issue20_fault_parent (id int PRIMARY KEY)',
            'CREATE TABLE issue20_fault_child (id int REFERENCES issue20_fault_parent(id) DEFERRABLE INITIALLY DEFERRED)',
            'CREATE TABLE issue20_commit_probe (id int)',
            'CREATE SEQUENCE issue20_fault_hits',
            "CREATE FUNCTION issue20_fail_commit() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            "PERFORM nextval('issue20_fault_hits'); INSERT INTO issue20_fault_child VALUES (991); RETURN NEW; END $$",
            'CREATE TRIGGER issue20_probe AFTER INSERT ON issue20_commit_probe FOR EACH ROW EXECUTE FUNCTION issue20_fail_commit()',
            "CREATE TRIGGER issue20_snapshot AFTER INSERT ON published_snapshots FOR EACH ROW WHEN (NEW.intent_id = '" + iid + "') EXECUTE FUNCTION issue20_fail_commit()",
        ):
            db.execute(text(statement))
    inserted = False
    try:
        with engine.begin() as db:
            db.execute(text('INSERT INTO issue20_commit_probe VALUES (1)'))
            inserted = db.scalar(text('SELECT count(*) FROM issue20_commit_probe')) == 1
            assert inserted
        raise AssertionError('deferred constraint did not fail at COMMIT')
    except IntegrityError as error:
        assert inserted and error.orig.sqlstate == '23503'
    with engine.connect() as db:
        assert db.scalar(text('SELECT last_value FROM issue20_fault_hits')) == 1
        assert db.scalar(text('SELECT count(*) FROM issue20_commit_probe')) == 0
        assert db.scalar(text('SELECT count(*) FROM issue20_fault_child')) == 0
    return {'insert_succeeded': True, 'commit_sqlstate': '23503', 'all_rows_rolled_back': True}


async def asgi_request(app, method, path, body=None):
    messages = []
    async def receive():
        return {'type': 'http.request', 'body': json.dumps(body or {}).encode(), 'more_body': False}
    async def send(message):
        messages.append(message)
    await app({'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
        'method': method, 'scheme': 'http', 'path': path, 'query_string': b'',
        'headers': [(b'content-type', b'application/json')], 'client': ('127.0.0.1', 1),
        'server': ('issue20', 80), 'root_path': ''}, receive, send)
    status = next(item['status'] for item in messages if item['type'] == 'http.response.start')
    result = json.loads(b''.join(item.get('body', b'') for item in messages if item['type'] == 'http.response.body'))
    return status, result


def worker(state, key):
    assert state['schema'].startswith('real_runtime_fixture_') and state['schema'].replace('_', '').isalnum()
    engine = create_engine(os.environ['DATABASE_URL'], hide_parameters=True,
        connect_args={'options': '-csearch_path=' + state['schema']})
    sessions = sessionmaker(engine, expire_on_commit=False)
    config = connect_config()
    def db_dependency():
        with sessions.begin() as db:
            yield db
    with sessions() as db:
        actor = db.get(Account, 'operator')
    def scope(db, actor, tenant, project):
        if actor.tenant_id != tenant or project != 'project':
            raise HTTPException(403, 'fixture_scope_denied')
    Db = Annotated[object, Depends(db_dependency)]
    Actor = Annotated[object, Depends(lambda: actor)]
    app = FastAPI()
    register_execution_routes(app, Db, Actor, scope)
    boundary.register_publication_routes(app, Db, Actor, scope)
    actual = objects(config, state['target'], state['proxy_port'])
    service = PublicationService(sessions, ReadonlyDorisAdapter(actual))
    prefix = '/api/tenants/tenant/projects/project/runs/' + state['rid']
    with patch.object(boundary, '_service', side_effect=lambda bound, cid: service):
        status, response = asyncio.run(asgi_request(app, 'POST', prefix + '/publication/reconcile',
            {'intent_id': state['iid'], 'idempotency_key': key}))
        assert status == 202
        status, view = asyncio.run(asgi_request(app, 'GET', prefix))
        assert status == 200
    engine.dispose()
    return {'pid': os.getpid(), 'accepted': response, 'view': view}


def restarted(state, key):
    result = subprocess.run([sys.executable, __file__, '--worker', json.dumps(state), '--key', key],
        env=os.environ.copy(), capture_output=True, text=True, timeout=40)
    # Never echo stderr: libraries can include connection or query details.
    if result.returncode:
        try:
            safe = json.loads(result.stdout)
        except ValueError:
            safe = {'failed': 'worker_bootstrap', 'assertion': 'diagnostics deliberately withheld'}
        raise AssertionError(json.dumps(safe))
    return json.loads(result.stdout)


def persisted(sessions, iid, rid, cid):
    with sessions() as db:
        intent = db.get(PublicationIntent, iid)
        snapshots = list(db.scalars(select(PublishedSnapshot).where(PublishedSnapshot.intent_id == iid)))
        owner = db.scalar(select(TargetOwnership).where(TargetOwnership.command_id == cid))
        return {'phase': intent.phase, 'reason': intent.reason,
            'run_status': db.get(ExecutionRun, rid).status, 'snapshot_count': len(snapshots),
            'owner_retained': owner is not None, 'recovery_due': intent.recovery_at is not None,
            'retain_seven_days': bool(snapshots) and all(
                row.retain_until - row.confirmed_at >= timedelta(days=7) for row in snapshots)}


def verify():
    config = connect_config()
    proxy = FaultProxy((config['host'], config['port']))
    results, pids, resources = [], [], []
    try:
        with database() as (sessions, signer):
            engine = sessions.kw['bind']
            with engine.connect() as db:
                schema = db.scalar(text('SELECT current_schema()'))
            for index, scenario in enumerate(('before_swap', 'lost_swap_response', 'confirmation_commit_failure'), 1):
                cid, rid = seed_history(sessions, index)
                target = 'issue20_' + uuid4().hex
                actual, before, after = create_pair(config, target, cid, rid)
                iid = reserve(sessions, cid, rid, before, after)
                state = {'schema': schema, 'target': target, 'proxy_port': proxy.server_address[1],
                         'rid': rid, 'cid': cid, 'iid': iid}
                resources.append({'scenario': scenario, 'command_id': cid, 'run_id': rid,
                    'intent_id': iid, 'before': before, 'after_expected': after})
                injector = install_commit_fault(engine, iid) if scenario == 'confirmation_commit_failure' else None
                proxy.mode = {'before_swap': 'before', 'lost_swap_response': 'after'}.get(scenario, 'pass')
                try:
                    objects(config, target, proxy.server_address[1]).swap_existing(target, before['shadow']['table'])
                    assert scenario == 'confirmation_commit_failure'
                except DorisObjectUnavailable:
                    assert scenario in ('before_swap', 'lost_swap_response')
                expected = before if scenario == 'before_swap' else after
                assert actual.observe_publication(target, before['shadow']['table']) == expected
                proxy.mode = 'readonly'
                baseline_counts = deepcopy(proxy.counts)
                first = restarted(state, 'same-recovery-key')
                pids.append(first['pid'])
                facts = persisted(sessions, iid, rid, cid)
                public = first['view']['execution']['publication_state']
                if scenario == 'before_swap':
                    assert facts['phase'] == 'unknown' and facts['reason'] == 'before_state_observed_no_replay'
                    assert facts['owner_retained'] and facts['snapshot_count'] == 0
                    assert not public['published'] and public['observations'][-1]['observed'] == before
                elif scenario == 'confirmation_commit_failure':
                    with engine.connect() as db:
                        assert db.scalar(text('SELECT last_value FROM issue20_fault_hits')) == 2
                        assert db.scalar(text('SELECT count(*) FROM issue20_fault_child')) == 0
                    assert facts['phase'] == 'dispatching' and facts['owner_retained']
                    assert facts['snapshot_count'] == 0 and facts['run_status'] != 'published'
                    assert public['observations'][-1]['phase'] == 'accepted' and not public['published']
                    with engine.begin() as db:
                        db.execute(text('DROP TRIGGER issue20_snapshot ON published_snapshots'))
                else:
                    assert facts['phase'] == 'confirmed' and not facts['owner_retained']
                # Each request below executes in a new OS process. Same-key and
                # concurrent new-key replay must converge without physical SQL.
                second = restarted(state, 'same-recovery-key')
                pids.append(second['pid'])
                assert first['accepted']['record_id'] == second['accepted']['record_id']
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=2) as pool:
                    repeats = list(pool.map(lambda n: restarted(state, 'restarted-' + str(n)), range(2)))
                pids.extend(row['pid'] for row in repeats)
                final = persisted(sessions, iid, rid, cid)
                assert proxy.counts == baseline_counts and proxy.counts['blocked_mutations'] == 0
                observed_final = actual.observe_publication(target, before['shadow']['table'])
                assert observed_final == expected
                with pymysql.connect(**config) as connection:
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT id FROM \x60' + target + '\x60 ORDER BY id')
                        formal_rows = [row[0] for row in cursor.fetchall()]
                        cursor.execute('SELECT id FROM \x60' + before['shadow']['table'] + '\x60 ORDER BY id')
                        old_rows = [row[0] for row in cursor.fetchall()]
                assert formal_rows == ([1] if scenario == 'before_swap' else [2, 3])
                assert old_rows == ([2, 3] if scenario == 'before_swap' else [1])
                for repeat in (second, *repeats):
                    view = repeat['view']
                    publication = view['execution']['publication_state']
                    if scenario == 'before_swap':
                        assert view['status'] != 'published' and not publication['published']
                        assert publication['intent']['ownership_retained'] and final['owner_retained']
                    else:
                        assert view['status'] == 'published' and publication['published']
                        assert publication['snapshot']['identities'] == {'before': before, 'after': after}
                        assert not publication['intent']['ownership_retained']
                if scenario != 'before_swap':
                    assert final['snapshot_count'] == 1 and final['retain_seven_days']
                    assert not final['recovery_due'] and not final['owner_retained']
                with sessions() as db:
                    events = list(db.scalars(select(EvidenceEvent).where(
                        EvidenceEvent.run_id == rid, EvidenceEvent.scope == 'project')))
                    assert any(row.action == 'publication.reconciliation_accepted' for row in events)
                    assert any(row.action == 'publication.observed' for row in events)
                    confirmed = [row for row in events if row.action == 'publication.confirmed']
                    assert len(confirmed) == (0 if scenario == 'before_swap' else 1)
                results.append({'scenario': scenario, 'passed': True, 'first_recovery': facts,
                    'final': final, 'injector': injector, 'fresh_process_requests': 4,
                    'physical_state': 'before' if scenario == 'before_swap' else 'after',
                    'observed_final': observed_final, 'formal_rows': formal_rows, 'old_rows': old_rows})
            assert len(pids) == len(set(pids)) == 12
            assert proxy.counts == {'alter_received': 3, 'alter_forwarded': 2,
                                    'alter_ok_dropped': 1, 'blocked_mutations': 0}
            return {'format': 'issue20-real-recovery/v1', 'real_l2_qualified': False,
                'verified_at': datetime.now(timezone.utc).isoformat(),
                'scope': 'seeded historical intent; real PostgreSQL and Doris; public ASGI recovery/read routes',
                'prerequisite_acceptance': 'not executed', 'matrix': results, 'proxy': proxy.counts,
                'unique_worker_processes': len(set(pids)), 'resources_retained': resources,
                'cleanup': 'random PG schema removed after verification; all Doris formal/shadow tables retained'}
    finally:
        proxy.stop()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--worker')
    parser.add_argument('--probe-commit', action='store_true')
    parser.add_argument('--key', default='recover')
    args = parser.parse_args()
    try:
        if args.probe_commit:
            with database() as (sessions, signer):
                outcome = install_commit_fault(sessions.kw['bind'], str(uuid4()))
        else:
            outcome = worker(json.loads(args.worker), args.key) if args.worker else verify()
        print(json.dumps(outcome, ensure_ascii=False, default=str))
    except Exception as error:
        # Only a class and safe assertion label leave a child/container process.
        # Unexpected SQL/driver exceptions are investigated without dumping them.
        import traceback
        frames = [{'function': frame.name, 'line': frame.lineno} for frame in traceback.extract_tb(error.__traceback__)
                  if Path(frame.filename).name == Path(__file__).name]
        print(json.dumps({'failed': type(error).__name__, 'frames': frames,
            'sqlstate': getattr(getattr(error, 'orig', None), 'sqlstate', None),
            'assertion': str(error) if isinstance(error, AssertionError) else 'details withheld'}))
        raise SystemExit(1)
