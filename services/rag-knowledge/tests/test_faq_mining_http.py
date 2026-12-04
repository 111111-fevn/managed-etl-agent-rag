"""HTTP behavior checks on the dedicated real PG database and real BGE embeddings."""
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

from knowledge_platform.app import create_app
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import connect, migrate

PASSWORD = 'Mining-review-test-2026'


@pytest.fixture
def chat_server():
    from chat_protocol import ChatProtocolServer
    with ChatProtocolServer() as server:
        yield server


@pytest.fixture
def setup(chat_server):
    dsn = os.environ['TEST_DATABASE_URL']
    assert conninfo_to_dict(dsn)['dbname'] in {'knowledge_review_test', 'knowledge_integration_test', 'knowledge_t05_test'}
    settings = Settings(database_url=dsn, jwt_secret='m' * 48, _env_file=None,
                        embedding_base_url='http://127.0.0.1:18081/v1', embedding_model='bge-m3',
                        embedding_dimension=1024, chat_base_url=chat_server.base_url, chat_model='chat-protocol-fixture',
                        knowledge_tokenizer_path=os.environ['KNOWLEDGE_TOKENIZER_PATH'],
                        model_endpoint_allowlist=f'http://127.0.0.1:18081/v1/embeddings,{chat_server.endpoint}')
    migrate(settings)
    with connect(settings) as db:
        db.execute('TRUNCATE faq_mining_configs,chat_turns,chat_conversations,knowledge_bases CASCADE')
        db.execute("INSERT INTO knowledge_bases(id) VALUES ('default')")
    username = f'mining-{uuid4()}'
    bootstrap_admin(settings, username, PASSWORD, '挖掘审核员')
    with TestClient(create_app(settings)) as client:
        response = client.post('/api/auth/login', json={'username': username, 'password': PASSWORD})
        assert response.status_code == 200, response.text
        client.headers['Authorization'] = 'Bearer ' + response.json()['access_token']
        owner = client.get('/api/auth/me').json()['id']
        assert client.put(f'/api/users/{owner}/operation-scope', json={
            'revision': 0, 'user_ids': [owner], 'department_ids': []}).status_code == 200
        yield client, settings, owner


def config(client, owner, **values):
    response = client.post('/api/faq-mining/configs', json={
        'name': '客服一周退款', 'user_ids': [owner], 'department_ids': [],
        'interval_minutes': 60, 'window_days': 7, 'min_frequency': 50,
        'semantic_threshold': 0.82, **values})
    assert response.status_code == 201, response.text
    return response.json()


def seed(settings, owner, questions, now):
    with connect(settings) as db:
        conversation = str(uuid4())
        db.execute('INSERT INTO chat_conversations(id,owner_id) VALUES (%s,%s)', (conversation, owner))
        for n, question in enumerate(questions):
            request_id = str(uuid4())
            db.execute('INSERT INTO chat_turns(request_id,owner_id,conversation_id,client_request_id,idempotency_key,'
                       'request_fingerprint,message_id,question,identity_snapshot,state,result_status,accepted_at) '
                       "VALUES (%s,%s,%s,%s,%s,'fixture',%s,%s,%s,'completed','insufficient',%s)",
                       (request_id, owner, conversation, request_id, request_id, str(uuid4()), question,
                        Jsonb({'fixture': 'labelled-refund-week-v1'}), now - timedelta(hours=n % 160)))


def test_controlled_schedule_persists_jobs_and_request_idempotency(setup):
    client, settings, owner = setup
    from knowledge_platform.faq_mining.worker import MiningWorker
    item = config(client, owner)
    now = datetime.now(timezone.utc) + timedelta(seconds=1)
    worker = MiningWorker(settings, clock=lambda: now)
    assert worker.schedule_due() == 1
    assert worker.schedule_due() == 0
    jobs = client.get('/api/faq-mining/jobs').json()['items']
    assert len(jobs) == 1 and jobs[0]['trigger'] == 'scheduled'
    key = str(uuid4())
    first = client.post('/api/faq-mining/jobs', headers={'Idempotency-Key': key}, json={'config_id': item['id']})
    second = client.post('/api/faq-mining/jobs', headers={'Idempotency-Key': key}, json={'config_id': item['id']})
    assert first.status_code == second.status_code == 202
    assert first.json()['id'] == second.json()['id']
    worker.clock = lambda: now + timedelta(minutes=61)
    assert worker.schedule_due() == 1


def launch(client, settings, item, *, runtime_factory=None):
    from knowledge_platform.faq_mining.worker import MiningWorker
    response = client.post('/api/faq-mining/jobs', headers={'Idempotency-Key': str(uuid4())}, json={'config_id': item['id']})
    assert response.status_code == 202, response.text
    job = response.json()
    kwargs = {'runtime_factory': runtime_factory} if runtime_factory else {}
    assert MiningWorker(settings, **kwargs).run_once(job_id=job['id'])
    return client.get(f"/api/faq-mining/jobs/{job['id']}").json()


def test_labelled_week_clusters_retries_reviews_and_live_operational_pruning(setup):
    client, settings, owner = setup
    from knowledge_platform.faq_mining.worker import MiningWorker
    from knowledge_platform.models import ModelError
    # 51 in-window positives, ten different-intent negatives and out-of-scope
    # repetitions. The production path uses real BGE vectors, never a test vector.
    positive = ['退款申请提交后多久能到账？', '申请退款后钱需要几天退回？', '退款一般要多久才能收到？']
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    seed(settings, owner, positive * 17 + ['如何开具增值税发票？'] * 10, now)
    role = client.post('/api/roles', json={'name': f'mining-observer-{uuid4()}', 'permissions': ['faq:read']}).json()
    outsider = client.post('/api/users', json={'username': f'outsider-{uuid4()}', 'display_name': '范围外',
                                               'password': PASSWORD, 'role_ids': [role['id']]}).json()
    seed(settings, outsider['id'], ['范围外订单退款多久到账？'] * 60, now)
    department = client.post('/api/departments', json={'name': f'客服-{uuid4()}'}).json()
    staff = client.post('/api/users', json={'username': f'staff-{uuid4()}', 'display_name': '客服',
                                            'password': PASSWORD, 'department_id': department['id']}).json()
    seed(settings, staff['id'], positive[:1], now)
    grant = client.put(f'/api/users/{owner}/operation-scope', json={'revision': 1, 'user_ids': [owner], 'department_ids': [department['id']]}).json()
    item = config(client, owner, department_ids=[department['id']])
    def fail_runtime(*args):
        raise ModelError('embedding_unavailable', 'private provider detail must never leave the server')
    failed = launch(client,settings,item,runtime_factory=fail_runtime)
    assert failed['status'] == 'failed' and failed['error_code'] == 'embedding_unavailable'
    assert 'private provider' not in str(failed)
    assert client.get('/api/faq-mining/candidates').json()['total'] == 0
    retry = client.post(f"/api/faq-mining/jobs/{failed['id']}/retry", json={'attempt': 1})
    assert retry.status_code == 202
    assert MiningWorker(settings).run_once(job_id=failed['id'])
    assert client.get(f"/api/faq-mining/jobs/{failed['id']}").json()['status'] == 'succeeded'
    result = client.get('/api/faq-mining/candidates').json()
    assert result['total'] == 1, result
    candidate = result['items'][0]
    assert candidate['frequency'] == 52 and set(candidate['variants']) == set(positive), candidate
    assert candidate['evaluation']['model'] == 'bge-m3' and len(candidate['evaluation']['model_version']) == 64
    assert candidate['answer'] is None and candidate['reference_answer'] is None and candidate['evidence_status'] == 'needs_evidence'
    again = launch(client,settings,item)
    assert again['status'] == 'succeeded'
    same = client.get('/api/faq-mining/candidates').json()
    assert same['total'] == 1 and same['items'][0]['id'] == candidate['id'] and same['items'][0]['frequency'] == 52
    edited = client.put(f"/api/faq-mining/candidates/{candidate['id']}", json={'revision': candidate['revision'], 'question': '退款到账时效', 'answer': '人工已核实：以原支付渠道时效为准。'})
    assert edited.status_code == 200, edited.text
    edited = edited.json()
    assert edited['reviewed_by'] == owner and edited['revision'] == candidate['revision'] + 1
    assert client.put(f"/api/faq-mining/candidates/{candidate['id']}", json={'revision': candidate['revision'], 'question': '过期写入', 'answer': '不得覆盖'}).status_code == 409
    # Moving a user out of a direct department immediately changes projection counts.
    moved = client.put(f"/api/users/{staff['id']}", json={'revision': staff['revision'], 'department_id': None})
    assert moved.status_code == 200, moved.text
    cropped = client.get(f"/api/faq-mining/candidates/{candidate['id']}").json()
    assert cropped['frequency'] == 51 and cropped['review_stale'] and cropped['answer'] is None
    rejected = client.post(f"/api/faq-mining/candidates/{candidate['id']}/reject", json={'revision': cropped['revision'], 'reason': '需要补充可核实资料'})
    assert rejected.status_code == 200 and rejected.json()['status'] == 'rejected'
    # Reader without mine/update/reject cannot write even with candidate identifiers.
    with TestClient(create_app(settings)) as reader:
        login = reader.post('/api/auth/login', json={'username': outsider['username'], 'password': PASSWORD}).json()
        reader.headers['Authorization'] = 'Bearer ' + login['access_token']
        assert reader.post('/api/faq-mining/jobs', headers={'Idempotency-Key': str(uuid4())}, json={'config_id': item['id']}).status_code == 403
        assert reader.put(f"/api/faq-mining/candidates/{candidate['id']}", json={'revision': cropped['revision'], 'question': '禁止', 'answer': '禁止'}).status_code == 403
        assert reader.post(f"/api/faq-mining/candidates/{candidate['id']}/reject", json={'revision': cropped['revision'], 'reason': '禁止'}).status_code == 403
        assert reader.get(f"/api/faq-mining/candidates/{candidate['id']}").status_code == 404
    assert client.put(f'/api/users/{owner}/operation-scope', json={'revision': grant['revision'], 'user_ids': [], 'department_ids': []}).status_code == 200
    assert client.get('/api/faq-mining/candidates').json() == {'items': [], 'total': 0}
    assert client.get(f"/api/faq-mining/candidates/{candidate['id']}").status_code == 404
    with connect(settings) as db:
        reviews = db.execute('SELECT * FROM faq_candidate_reviews WHERE candidate_id=%s ORDER BY created_at', (candidate['id'],)).fetchall()
        assert [r['action'] for r in reviews] == ['edit', 'reject']
        assert all(r['actor_id'] == owner and r['revision_after'] == r['revision_before']+1 for r in reviews)


def test_http_chat_collection_and_current_source_acl_prune_reference_and_draft(setup):
    client, settings, owner = setup
    from test_chat_http import import_document, ask, events
    document = import_document(client)
    for _ in range(2):
        response = ask(client)
        assert response.status_code == 200
        assert events(response)[-1][1]['status'] == 'completed', response.text
    item = config(client,owner,min_frequency=2)
    job = launch(client,settings,item)
    assert job['status'] == 'succeeded', job
    candidate = client.get('/api/faq-mining/candidates').json()['items'][0]
    assert candidate['frequency'] == 2 and candidate['evidence'] and candidate['reference_answer']
    assert all(e['document_id'] == document for e in candidate['evidence'])
    edited = client.put(f"/api/faq-mining/candidates/{candidate['id']}", json={'revision': candidate['revision'], 'question': candidate['question'], 'answer': 'AX-100 每运行500小时清洁过滤器。'}).json()
    assert edited['answer'] and not edited['review_stale']
    # Revoke content read via the actual ACL endpoint, retaining operational authority.
    acl = client.get(f'/api/documents/{document}')
    assert acl.status_code == 200, acl.text
    response = client.put(f'/api/documents/{document}/acl', json={'revision': acl.json()['revision'], 'global': False, 'user_ids': [], 'department_ids': [], 'role_ids': []})
    assert response.status_code == 200, response.text
    hidden = client.get(f"/api/faq-mining/candidates/{candidate['id']}").json()
    assert hidden['frequency'] == 2 and hidden['evidence'] == [] and hidden['reference_answer'] is None
    assert hidden['answer'] is None and hidden['review_stale']
