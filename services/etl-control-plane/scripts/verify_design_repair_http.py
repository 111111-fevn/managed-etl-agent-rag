"""L1 controlled OpenAI HTTP, public design API and real PG. Not real-model L2."""
import argparse
from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import subprocess
import sys
import time
from isolated_api_fixture import isolated_api
from verify_identity import Client

SENTINEL = 'PROFILE_SECRET_SENTINEL_22'

@contextmanager
def model_peer():
    requests, replies = [], []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            reply = replies.pop(0)
            if isinstance(reply, tuple):
                entered, release = reply; entered.set(); release.wait(timeout=10); return
            if reply == 'failure':
                self.send_response(503); self.end_headers(); self.wfile.write(SENTINEL.encode()); return
            raw = json.dumps({'choices': [{'message': {'content': json.dumps(reply)}}]}).encode()
            self.send_response(200); self.send_header('Content-Type', 'application/json')
            self.end_headers(); self.wfile.write(raw)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
    try: yield server.server_port, requests, replies
    finally: server.shutdown(); server.server_close(); worker.join(timeout=5)

def serve_restart_probe(schema):
    import uvicorn
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app import main as application
    from app.db import engine
    from app.managed_secrets import SecretProvider
    from app.evidence_signing import EvidenceSigner
    from app.connector_policy import ResourcePolicy
    isolated = create_engine(engine.url, pool_pre_ping=True, connect_args={'options': f'-csearch_path={schema}'})
    factory = sessionmaker(isolated, expire_on_commit=False)
    def database():
        with factory.begin() as db: yield db
    application.app.dependency_overrides[application.database] = database
    application.app.state.secret_provider = SecretProvider()
    application.app.state.evidence_signer = EvidenceSigner()
    application.app.state.connector_policy = ResourcePolicy()
    uvicorn.run(application.app, host='127.0.0.1', port=8133, lifespan='off', log_level='critical')


@contextmanager
def probe_process(schema):
    import urllib.error
    import urllib.request
    process = subprocess.Popen([sys.executable, __file__, '--serve-restart-probe', schema],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            if process.poll() is not None: raise AssertionError('restart probe API exited before readiness')
            try: urllib.request.urlopen('http://127.0.0.1:8133/api/me', timeout=.2)
            except urllib.error.HTTPError: break
            except OSError: time.sleep(.05)
        else: raise AssertionError('restart probe API did not start')
        yield process
    finally:
        if process.poll() is None: process.terminate()
        try: process.wait(timeout=5)
        except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)


def assert_process_restart(schema, credentials, forbidden, path, revision, expected_count, status='repair_exhausted'):
    for _ in range(2):
        with probe_process(schema):
            client = Client('http://127.0.0.1:8133', forbidden); client.login(credentials, 'maker')
            restored = client.call('GET', path)
            assert restored['repair_count'] == expected_count and restored['status'] == status, restored
            client.call('POST', path + '/repair', {'expected_revision': revision}, expected=409)


def assert_interrupted_reservation(schema, credentials, forbidden, path, row, replies):
    entered, release = threading.Event(), threading.Event()
    replies.append((entered, release))
    errors = []
    with probe_process(schema) as process:
        client = Client('http://127.0.0.1:8133', forbidden); client.login(credentials, 'maker')
        def call():
            try: client.call('POST', path + '/repair', {'expected_revision': row['revision'], 'profile_id': 'primary'})
            except Exception as error: errors.append(type(error).__name__)
        request = threading.Thread(target=call, daemon=True); request.start()
        assert entered.wait(timeout=10), 'model request did not reach controlled peer'
        process.kill(); process.wait(timeout=5); release.set(); request.join(timeout=5)
        assert errors, 'killed request must not return a successful repair'
    assert_process_restart(schema, credentials, forbidden, path, row['revision'], 1, 'failed')


@contextmanager
def rollback_response_transaction(application, session, target):
    """Fault injection behind public HTTP: checkpoint commits, outer SQL does not."""
    from fastapi import Request
    original = application.app.dependency_overrides[application.database]
    def database(request: Request):
        with session() as db:
            try:
                yield db
                if request.url.path == target and request.method == 'POST': db.rollback()
                else: db.commit()
            except BaseException:
                db.rollback(); raise
    application.app.dependency_overrides[application.database] = database
    try: yield
    finally: application.app.dependency_overrides[application.database] = original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--credentials', type=Path, default=Path('/runtime/bootstrap-demo.json'))
    parser.add_argument('--other-credentials', type=Path, default=Path('/runtime/bootstrap-isolation.json'))
    args = parser.parse_args()
    credentials = json.loads(args.credentials.read_text(encoding='utf-8'))
    other = json.loads(args.other_credentials.read_text(encoding='utf-8'))
    from app import main as application
    from app.model_profiles import ModelProfiles
    with model_peer() as (port, calls, replies):
        profiles = [{'id': key, 'label': label, 'model': key + '-model',
                     'base_url': f'http://127.0.0.1:{port}/v1', 'api_key_env': 'REPAIR_TEST_KEY'}
                    for key, label in [('primary', '主模型'), ('secondary', '第二模型')]]
        os.environ.update({'DESIGN_MODEL_PROFILES_JSON': json.dumps(profiles), 'REPAIR_TEST_KEY': SENTINEL})
        application.app.state.model_profiles = ModelProfiles.from_environment({
            'DESIGN_MODEL_PROFILES_JSON': json.dumps(profiles), 'REPAIR_TEST_KEY': SENTINEL})
        with isolated_api('design22', 8132) as (session, schema):
            forbidden = [SENTINEL] + [a['password'] for c in (credentials, other) for a in c['accounts'].values()]
            maker, auditor, outsider = [Client('http://127.0.0.1:8132', forbidden) for _ in range(3)]
            maker.login(credentials, 'maker'); auditor.login(credentials, 'auditor'); outsider.login(other, 'maker')
            base = f"/api/tenants/{credentials['tenant_id']}/projects/{credentials['project_id']}/studio"
            listed = maker.call('GET', base + '/model-profiles')
            assert [p['id'] for p in listed] == ['primary', 'secondary']
            assert all(p['fallback'] is False and p['source'] == 'managed_secret' for p in listed)
            outsider.call('GET', base + '/model-profiles', expected=403)
            foreign_project_base = base.replace(credentials['project_id'], other['project_id'])
            maker.call('GET', foreign_project_base + '/model-profiles', expected=403)
            plan = deepcopy(next(c['plan'] for c in maker.call('GET', base + '/candidates') if c['assessment']['passed']))
            refs = [{'profile_id': plan[k]['profile_id'], 'table': plan[k]['table']} for k in ('source', 'target')]
            for bad_refs in [[{**refs[0], 'samples': [SENTINEL]}], [{**refs[0], 'table': 12}]]:
                count = len(calls)
                maker.call('POST', base + '/workflows', {'name': '拒绝额外字段与错误类型', 'requirement': '同步',
                    'metadata': bad_refs, 'profile_id': 'primary'}, expected=422)
                assert len(calls) == count
            broken = deepcopy(plan); broken['mappings'][0]['operation'] = 'typo'
            def create(initial=broken):
                replies.append({'plan': initial})
                result = maker.call('POST', base + '/workflows', {'name': '有限修复验收',
                    'requirement': '按已授权字段直接投影，不改变预算和业务规则', 'metadata': refs,
                    'profile_id': 'primary'}, expected=201)
                assert result['status'] == 'blocked' and result['repair_count'] == 0, result
                assert result['profile_id'] == 'primary' and result['model_source']['source'] == 'managed_secret'
                assert calls[-1]['model'] == 'primary-model'
                return result
            def repair(row, reply, profile='primary'):
                replies.append(reply)
                return maker.call('POST', base + '/workflows/' + row['id'] + '/repair',
                    {'expected_revision': row['revision'], 'profile_id': profile})
            row = create(); path = base + '/workflows/' + row['id']
            auditor.call('POST', path + '/repair', {'expected_revision': row['revision']}, expected=403)
            outsider.call('GET', path, expected=403)
            maker.call('GET', foreign_project_base + '/workflows/' + row['id'], expected=403)
            outsider.call('POST', path + '/repair', {'expected_revision': row['revision']}, expected=403)
            maker.call('POST', path + '/repair', {'expected_revision': row['revision'],
                'base_url': 'https://attacker.invalid/v1', 'api_key': SENTINEL}, expected=422)
            maker.call('POST', path + '/repair', {'expected_revision': row['revision'], 'profile_id': 'arbitrary'}, expected=422)
            def candidate_events(workflow_id):
                events = auditor.call('GET', base.removesuffix('/studio') + '/evidence')['events']
                return [event for event in events if event['action'] == 'studio.candidate_created'
                        and event['facts'].get('workflow_id') == workflow_id]
            def assert_candidate_event(workflow):
                events = candidate_events(workflow['id'])
                assert len(events) == 1, 'each workflow candidate must have one atomic evidence event'
                assert events[0]['facts'] == {'candidate_id': workflow['candidate_id'], 'revision': 1,
                    'passed': True, 'workflow_id': workflow['id'], 'workflow_revision': workflow['revision']}
                for _ in range(2): maker.call('GET', base + '/workflows/' + workflow['id'])
                assert candidate_events(workflow['id']) == events, 'GET recovery must not duplicate candidate evidence'
            # Ordinary resume (zero repairs) must recover independently committed graph progress.
            for reply in ({'questions': ['第二次确认？']}, {'plan': plan}):
                replies.append({'questions': ['保持当前规则？']})
                ordinary = maker.call('POST', base + '/workflows', {'name': '普通继续回滚恢复',
                    'requirement': '先确认', 'metadata': refs, 'profile_id': 'primary'}, expected=201)
                ordinary_path = base + '/workflows/' + ordinary['id']
                replies.append(reply)
                with rollback_response_transaction(application, session, ordinary_path + '/resume'):
                    completed = maker.call('POST', ordinary_path + '/resume',
                        {'expected_revision': ordinary['revision'], 'answer': '是'})
                restored = maker.call('GET', ordinary_path)
                assert restored['status'] == completed['status'] and restored['revision'] == completed['revision'], 'zero-repair checkpoint must recover status and revision'
                assert restored['conversation_history'] == completed['conversation_history']
                assert restored['plan'] == completed['plan'] and restored['assessment'] == completed['assessment']
                if restored['status'] == 'ready': assert_candidate_event(restored)
                count = len(calls)
                maker.call('POST', ordinary_path + '/resume', {'expected_revision': ordinary['revision'], 'answer': '重复'}, expected=409)
                assert len(calls) == count
            before_count = len(calls)
            repaired = repair(row, {'plan': plan}, 'secondary')
            assert repaired['status'] == 'ready' and repaired['repair_count'] == 1
            assert_candidate_event(repaired)
            assert calls[-1]['model'] == 'secondary-model' and len(calls) == before_count + 1
            history = repaired['repair_history']; assert len(history) == 1
            assert history[0]['before'] == broken and history[0]['after'] == plan
            assert history[0]['profile_id'] == 'secondary' and history[0]['model_source']['fallback'] is False
            gate_names = {gate['gate'] for gate in history[0]['assessment']['gates']}
            assert history[0]['assessment']['passed']
            assert {'syntax', 'resources', 'tools', 'budget', 'mapping', 'schema', 'quality'} <= gate_names
            assert maker.call('GET', path)['repair_history'] == history
            maker.call('POST', path + '/repair', {'expected_revision': row['revision']}, expected=409)
            assert len(calls) == before_count + 1
            frozen = maker.call('POST', base.removesuffix('/studio') + '/versions', {'candidate_id': repaired['candidate_id'], 'expected_revision': 1}, expected=201)
            candidate = maker.call('GET', base + '/candidates/' + repaired['candidate_id'])
            candidate = maker.call('PUT', base + '/candidates/' + candidate['id'], {'name': candidate['name'],
                'expected_revision': candidate['revision'], 'plan': candidate['plan']})
            frozen2 = maker.call('POST', base.removesuffix('/studio') + '/versions', {'candidate_id': candidate['id'], 'expected_revision': candidate['revision']}, expected=201)
            assert frozen2['id'] != frozen['id']
            assert maker.call('GET', base.removesuffix('/studio') + '/versions/' + frozen['id']) == frozen
            # Each resume runs in a fresh API interpreter; the HTTP peer sees durable Q/A.
            question1, question2 = '是否保持当前字段直接映射？', '是否保持已有质量规则和预算？'
            replies.append({'questions': [question1]})
            discussed = maker.call('POST', base + '/workflows', {'name': '问答历史跨进程恢复',
                'requirement': '请先逐项确认业务规则', 'metadata': refs, 'profile_id': 'primary'}, expected=201)
            discussion_path = base + '/workflows/' + discussed['id']
            expected_history = []
            for question, reply in [(question1, {'questions': [question2]}), (question2, {'plan': broken})]:
                replies.append(reply)
                with probe_process(schema):
                    resumed_client = Client('http://127.0.0.1:8133', forbidden)
                    resumed_client.login(credentials, 'maker')
                    discussed = resumed_client.call('POST', discussion_path + '/resume',
                        {'expected_revision': discussed['revision'], 'answer': '是'})
                    expected_history.append({'questions': [question], 'answer': '是'})
                    context = json.loads(calls[-1]['messages'][-1]['content'])
                    assert context.get('conversation_history') == expected_history, 'model must receive ordered original Q/A exactly once after restart'
                    call_count = len(calls)
                    resumed_client.call('POST', discussion_path + '/resume',
                        {'expected_revision': discussed['revision'] - 1, 'answer': '重复'}, expected=409)
                    assert len(calls) == call_count
            assert discussed['status'] == 'blocked'
            assert maker.call('GET', discussion_path)['conversation_history'] == expected_history
            discussed = repair(discussed, {'plan': plan})
            assert json.loads(calls[-1]['messages'][-1]['content'])['conversation_history'] == expected_history
            assert_candidate_event(discussed)
            replies.append({'plan': plan})
            initial_ready = maker.call('POST', base + '/workflows', {'name': '首次生成审计',
                'requirement': '按授权字段直接映射', 'metadata': refs, 'profile_id': 'primary'}, expected=201)
            assert initial_ready['status'] == 'ready'
            assert_candidate_event(initial_ready)
            row = create(); exhausted_path = base + '/workflows/' + row['id']
            row = repair(row, {'plan': broken}); assert row['repair_count'] == 1 and row['status'] == 'blocked'
            row = maker.call('GET', exhausted_path)
            row = repair(row, {'plan': broken}); assert row['repair_count'] == 2 and row['status'] == 'repair_exhausted'
            count = len(calls)
            maker.call('POST', exhausted_path + '/repair', {'expected_revision': row['revision']}, expected=409)
            assert len(calls) == count and maker.call('GET', exhausted_path)['repair_count'] == 2
            assert_process_restart(schema, credentials, forbidden, exhausted_path, row['revision'], 2)
            assert len(calls) == count
            row = create()
            assert_interrupted_reservation(schema, credentials, forbidden, base + '/workflows/' + row['id'], row, replies)
            interrupted = maker.call('GET', base + '/workflows/' + row['id'])
            assert interrupted['failure']['code'] == 'repair_interrupted' and interrupted['repair_count'] == 1
            row = create(); expanded = deepcopy(plan); expanded['budget']['max_rows'] += 1
            row = repair(row, {'plan': expanded})
            assert row['status'] == 'human_required' and row['plan'] == broken
            assert row['failure']['code'] == 'protected_change'
            confirmation_path = base + '/workflows/' + row['id'] + '/clarify'
            count = len(calls)
            auditor.call('POST', confirmation_path, {'expected_revision': row['revision'], 'answer': '确认', 'plan': plan}, expected=403)
            confirmed = maker.call('POST', confirmation_path, {'expected_revision': row['revision'],
                'answer': '人工确认保持原资源、预算与业务规则，仅修正技术语法', 'plan': plan})
            assert confirmed['status'] == 'ready' and confirmed['repair_count'] == 1
            assert_candidate_event(confirmed)
            assert len(calls) == count and confirmed['human_confirmations'][-1]['answer']
            row = create(); row = repair(row, {'questions': ['该业务映射是否正确？']})
            rollback_path = base + '/workflows/' + row['id']
            stale_revision = row['revision']; count = len(calls)
            with rollback_response_transaction(application, session, rollback_path + '/clarify'):
                result = maker.call('POST', rollback_path + '/clarify', {'expected_revision': stale_revision,
                    'answer': '明确确认原字段映射和预算，仅修正技术错误', 'plan': plan})
                assert result['status'] == 'ready'
            from sqlalchemy import select
            from app.design_sessions import DesignWorkflow
            with session() as db:
                stale = db.scalar(select(DesignWorkflow).where(DesignWorkflow.id == row['id']))
                assert stale.status == 'human_required' and stale.revision == stale_revision
                assert stale.candidate_id is None
                from app.studio import Candidate
                assert db.get(Candidate, result['candidate_id']) is None
            assert candidate_events(row['id']) == [], 'rollback must not leave orphan candidate evidence'
            restored = maker.call('GET', rollback_path)
            assert restored['status'] == 'ready' and restored['candidate_id']
            assert_candidate_event(restored)
            assert restored['revision'] > stale_revision and restored['repair_count'] == 1
            assert restored['human_confirmations'][-1]['answer'] and len(calls) == count
            maker.call('POST', rollback_path + '/clarify', {'expected_revision': stale_revision,
                'answer': '重复旧修订请求', 'plan': plan}, expected=409)
            assert len(calls) == count
            row = create(); row = repair(row, {'questions': ['该业务映射是否正确？']})
            assert row['status'] == 'human_required' and row['questions']
            row = create(); count = len(calls); row = repair(row, 'failure')
            assert row['status'] == 'failed' and row['failure']['code'] == 'model_unavailable'
            assert len(calls) == count + 1 and row['repair_count'] == 1
            row = create(); row = repair(row, {'questions': [SENTINEL]})
            assert row['status'] == 'failed' and row['failure']['code'] == 'model_output_invalid'
            assert SENTINEL not in json.dumps(row)
            for call in calls:
                context = json.dumps(call)
                assert SENTINEL not in context and 'samples' not in context and 'secret_reference_id' not in context
            from sqlalchemy import text
            with session() as db:
                rows = db.execute(text(f'SELECT content, metadata_content FROM {schema}.design_checkpoints')).all()
                writes = db.execute(text(f'SELECT content FROM {schema}.design_checkpoint_writes')).scalars().all()
                payloads = [bytes(value) for row in rows for value in row] + [bytes(value) for value in writes]
                assert rows and all(SENTINEL.encode() not in raw for raw in payloads)
            print(json.dumps({'level': 'L1 controlled HTTP / real PostgreSQL', 'passed': True,
                'checks': ['two managed profiles and actual model routing', 'technical repair and full gates',
                'durable two-attempt limit and duplicate rejection', 'business changes require human',
                'immutable freeze creates new version', 'tenant/role denial', 'no fallback or secret leakage'],
                'real_model_L2': 'not claimed'}, ensure_ascii=False))
        del application.app.state.model_profiles

if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--serve-restart-probe': serve_restart_probe(sys.argv[2])
    else: main()
