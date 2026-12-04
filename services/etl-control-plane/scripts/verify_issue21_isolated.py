"""Re-run standard profiles with own identities and schemas, never clone public data.

Only the explicitly mounted connector JSON is read. API uses its real HTTP routes,
PostgreSQL and Redis; application lifespan is replaced by the isolated fixture.
No SeaTunnel job is submitted. The broker probe uses the production Celery task
serializer and a unique queue that is consumed and deleted by this invocation.
"""
import base64
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from uuid import uuid4

# These keys belong only to this ephemeral verifier, not the shared deployment.
os.environ['EVIDENCE_SIGNING_KEY'] = base64.b64encode(secrets.token_bytes(32)).decode()
os.environ['SECRET_MASTER_KEY'] = base64.b64encode(secrets.token_bytes(32)).decode()
os.environ['EXECUTION_ADAPTER'] = 'real'

import uvicorn
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from app import main
from app.bootstrap import IDENTITIES
from app.connector_policy import ResourcePolicy
from app.db import Base, engine
from app.evidence_signing import EvidenceSigner
from app.managed_secrets import SecretProvider
from app.models import Account, Membership, Project, Tenant
from app.security import hash_password, sessions, session_key
import verify_vault_profile as suite
from issue21_evidence import scan_value, TrackedClient

credentials = {'tenant': 'issue21_' + uuid4().hex[:12], 'tenant_id': str(uuid4()),
    'project_id': str(uuid4()), 'accounts': {name: {'id': str(uuid4()), 'password': secrets.token_urlsafe(24)}
    for name, _, _ in IDENTITIES}}
value = json.loads(Path('/connector/secrets.json').read_text())['mysql']['password']
forbidden = [value, os.environ['VAULT_TOKEN'], os.environ['EVIDENCE_SIGNING_KEY'],
    os.environ['SECRET_MASTER_KEY']] + [x['password'] for x in credentials['accounts'].values()]
responses = []
session_tokens = []
counts = {'schemas': 0, 'persisted_json_bytes': 0, 'public_response_bytes': 0,
    'evidence_artifacts': 0, 'broker_messages': 0}

def safe(raw):
    return scan_value(raw, forbidden)

class RecordingClient(TrackedClient):
    def __init__(self, url, forbidden_plaintext):
        def record(path, result):
            raw = json.dumps(result, ensure_ascii=False)
            safe(raw)
            counts['public_response_bytes'] += len(raw.encode())
            if path.endswith('/evidence/export'):
                responses.append(raw)
        super().__init__(url, forbidden_plaintext, tokens=session_tokens, on_response=record)

@contextmanager
def own_api(prefix, port):
    forbidden.extend([suite.RW, suite.DENIED])
    schema = 'issue21_' + uuid4().hex
    isolated = create_engine(engine.url, hide_parameters=True,
        connect_args={'options': '-csearch_path=' + schema})
    session = sessionmaker(isolated, expire_on_commit=False)
    server = thread = None
    previous = main.app.dependency_overrides.copy()
    try:
        with engine.begin() as db:
            db.execute(text('CREATE SCHEMA ' + schema))
            Base.metadata.create_all(db.execution_options(schema_translate_map={None: schema}))
        counts['schemas'] += 1
        with session.begin() as db:
            tenant = Tenant(id=credentials['tenant_id'], slug=credentials['tenant'], name='Own acceptance tenant')
            project = Project(id=credentials['project_id'], tenant_id=tenant.id, slug='own', name='Own acceptance project')
            db.add(tenant); db.flush(); db.add(project); db.flush()
            for name, display, roles in IDENTITIES:
                own = credentials['accounts'][name]
                account = Account(id=own['id'], tenant_id=tenant.id, username=name,
                    display_name=display, password_hash=hash_password(own['password']), tenant_admin=name == 'admin')
                db.add(account); db.flush()
                db.add(Membership(tenant_id=tenant.id, project_id=project.id, account_id=account.id, roles=roles))
        def database():
            with session.begin() as db:
                yield db
        main.app.dependency_overrides[main.database] = database
        main.app.state.secret_provider = SecretProvider()
        main.app.state.evidence_signer = EvidenceSigner()
        main.app.state.connector_policy = ResourcePolicy()
        server = uvicorn.Server(uvicorn.Config(main.app, host='127.0.0.1', port=port,
            lifespan='off', log_level='info', access_log=True))
        thread = threading.Thread(target=server.run, daemon=True); thread.start()
        for _ in range(100):
            if server.started: break
            time.sleep(.05)
        assert server.started, 'own API did not start'
        # A successful login may create a Redis session before response handling fails.
        before = set(session_tokens)
        failing_client = RecordingClient('http://127.0.0.1:' + str(port), [])
        try:
            failing_client.call('POST', '/api/login', {'tenant': credentials['tenant'],
                'username': 'maker', 'password': credentials['accounts']['maker']['password']}, expected=201)
        except AssertionError:
            pass
        else:
            raise AssertionError('response failure probe was not reached')
        new_tokens = set(session_tokens) - before
        assert len(new_tokens) == 1 and all(sessions.exists(session_key(token)) for token in new_tokens)
        counts['failed_response_sessions_tracked'] = counts.get('failed_response_sessions_tracked', 0) + 1
        yield session, schema
        with session() as db:
            # Prove the DBAPI binary path rejects plaintext before row_to_json hex encoding.
            sentinel = secrets.token_urlsafe(24)
            blob = db.scalar(text('SELECT CAST(:payload AS bytea)'), {'payload': sentinel.encode()})
            try:
                scan_value(blob, [sentinel])
            except AssertionError:
                counts['raw_binary_negative_checks'] = counts.get('raw_binary_negative_checks', 0) + 1
            else:
                raise AssertionError('raw binary scan did not reject plaintext')
            for table in Base.metadata.sorted_tables:
                for row in db.execute(text('SELECT * FROM "' + table.name + '"')).mappings():
                    counts['persisted_raw_bytes'] = counts.get('persisted_raw_bytes', 0) + safe(row)
                    for item in row.values():
                        if isinstance(item, (bytes, bytearray, memoryview)):
                            counts['persisted_blob_fields'] = counts.get('persisted_blob_fields', 0) + 1
                            counts['persisted_blob_bytes'] = counts.get('persisted_blob_bytes', 0) + len(item)
                for raw in db.scalars(text('SELECT row_to_json(t)::text FROM "' + table.name + '" t')):
                    safe(raw)
                    counts['persisted_json_bytes'] += len(raw.encode())
    finally:
        if server: server.should_exit = True
        if thread: thread.join(timeout=5)
        main.app.dependency_overrides.clear(); main.app.dependency_overrides.update(previous)
        isolated.dispose()
        with engine.begin() as db:
            db.execute(text('DROP SCHEMA IF EXISTS ' + schema + ' CASCADE'))
            assert db.scalar(text('SELECT count(*) FROM information_schema.schemata WHERE schema_name=:name'), {'name': schema}) == 0
        counts['schemas_removed'] = counts.get('schemas_removed', 0) + 1


def run():
    output = Path('/output')
    log = io.StringIO()
    handler = logging.StreamHandler(log)
    logging.getLogger().addHandler(handler)
    suite.Client = RecordingClient
    suite.isolated_api = own_api
    try:
        with redirect_stdout(log), redirect_stderr(log):
            suite.main_run('/tmp/base-report.json', credentials, value)
            forbidden.extend([suite.RW, suite.DENIED])
            # Send through the actual Celery Redis serializer, never a shared queue.
            from app.celery_app import execute
            from redis import Redis
            broker = Redis.from_url(os.environ['REDIS_URL'])
            queue = 'issue21_' + uuid4().hex
            command_id = str(uuid4())
            try:
                execute.apply_async(args=[command_id], queue=queue)
                captured = broker.lpop(queue)
                assert captured is not None, 'actual broker message missing'
                raw = captured.decode()
                safe(raw)
                packet = json.loads(raw)
                body = json.loads(base64.b64decode(packet['body']))
                assert body[0] == [command_id] and body[1] == {}, 'broker arguments contain more than command identity'
                safe(json.dumps(body))
                counts['broker_messages'] = 1
                counts['broker_bytes'] = len(captured)
            finally:
                # Only this invocation's exact queue/binding, no shared flush.
                broker.delete(queue, '_kombu.binding.' + queue)
                assert broker.exists(queue, '_kombu.binding.' + queue) == 0
                counts['queues_removed'] = 1
            for index, raw in enumerate(responses):
                safe(raw)
                (output / ('evidence-' + str(index) + '.json')).write_text(raw)
                counts['evidence_artifacts'] += 1
        safe(log.getvalue())
        (output / 'application.log').write_text(log.getvalue())
        for token in set(session_tokens):
            sessions.delete(session_key(token))
            assert not sessions.exists(session_key(token))
        counts['own_sessions_removed'] = len(set(session_tokens))
        report = json.loads(Path('/tmp/base-report.json').read_text())
        report.update(verified_at=datetime.now(timezone.utc).isoformat(), standard_profile='vault',
            own_identity=True, public_data_cloned=False, private_identity_mount=False,
            log_plaintext_scan=True, persisted_artifact_plaintext_scan=True, persisted_raw_plaintext_scan=True,
            broker_plaintext_scan=True,
            application_log_bytes=len(log.getvalue().encode()), counts=counts)
        # The host validates this report and all cleanup before publishing its file.
        print(json.dumps(report, ensure_ascii=False))
    except Exception as error:
        # No raw diagnostics may reveal fixture credentials or request bodies.
        import traceback
        frames = [{'file': Path(f.filename).name, 'line': f.lineno, 'function': f.name}
            for f in traceback.extract_tb(error.__traceback__)]
        print(json.dumps({'failed': type(error).__name__, 'message_sha256': hashlib.sha256(str(error).encode()).hexdigest(),
            'frames': frames}))
        raise SystemExit(1) from None
    finally:
        for token in set(session_tokens):
            sessions.delete(session_key(token))
        logging.getLogger().removeHandler(handler)

if __name__ == '__main__':
    run()
