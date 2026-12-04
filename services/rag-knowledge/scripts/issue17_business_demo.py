"""Real HTTP business demos for #17. Destructively owns knowledge_t05_test only.

Chat is the existing chat-only protocol fixture; PG/vector/BM25/BGE remain real.
No generated answer quality or real Chat latency/usage is claimed.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, closing, ExitStack
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import httpx
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from chat_protocol import ChatProtocolServer
from knowledge_platform.app import create_app
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import connect, migrate
from knowledge_platform.knowledge.worker import ImportWorker
from knowledge_platform.faq_mining.worker import MiningWorker

DATASET = ROOT / 'docs/verification/fixtures/knowledge-refund-week-v1.json'
TRACE = []
REPORT_PATH = None
PROGRESS = {}


def checkpoint(stage, value):
    PROGRESS[stage] = value
    if REPORT_PATH:
        REPORT_PATH.with_suffix('.progress.json').write_text(
            json.dumps({'fixture': True, 'stages': PROGRESS, 'http_trace': TRACE}, ensure_ascii=False, indent=2, default=str), encoding='utf-8')


def redact(value):
    if isinstance(value, dict):
        return {k: ('[redacted]' if any(part.lower() in k.lower() for part in ('password', 'token', 'secret', 'authorization')) else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def request(client, method, path, code=200, **kwargs):
    started = monotonic()
    response = client.request(method, path, **kwargs)
    try:
        output = redact(response.json())
    except ValueError:
        output = {'sha256': hashlib.sha256(response.content).hexdigest(), 'bytes': len(response.content),
                  'content_type': response.headers.get('content-type')}
    uploads = kwargs.get('files')
    TRACE.append({'identity': getattr(client, '_demo_identity', 'bootstrap-admin'),
                  'method': method, 'path': path, 'expected_status': code, 'status': response.status_code,
                  'input': redact(kwargs.get('json', kwargs.get('data'))),
                  'uploads': [{'filename': entry[0], 'content_sha256': hashlib.sha256(entry[1]).hexdigest(), 'bytes': len(entry[1])} for entry in uploads.values()] if isinstance(uploads, dict) else None,
                  'output': output, 'request_id': response.headers.get('X-Request-ID'),
                  'seconds': round(monotonic() - started, 6)})
    assert response.status_code == code, (method, path, response.status_code, response.text)
    return response


def data(client, method, path, code=200, **kwargs):
    return request(client, method, path, code, **kwargs).json()


def events(response):
    parsed = []
    for block in response.text.split('\n\n'):
        name, payload = 'message', {}
        for line in block.splitlines():
            if line.startswith('event:'):
                name = line[6:].strip()
            elif line.startswith('data:'):
                payload = json.loads(line[5:].strip())
        if payload:
            parsed.append((name, payload))
    return parsed


def ask(client, question, **body):
    response = request(client, 'POST', '/chat', headers={'Idempotency-Key': str(uuid4())},
                       json={'question': question, 'client_request_id': str(uuid4()), **body})
    stream = events(response)
    assert stream and stream[-1][0] == 'done', response.text
    TRACE.append({'identity': getattr(client, '_demo_identity', 'bootstrap-admin'), 'method': 'SSE',
                  'path': '/chat', 'request_id': response.headers.get('X-Request-ID'),
                  'events': [{'event': name, 'data': redact(payload)} for name, payload in stream]})
    return {'meta': stream[0][1], 'done': stream[-1][1],
            'citations': next((item['items'] for kind, item in stream if kind == 'citations'), []),
            'answer': ''.join(item.get('content', '') for kind, item in stream if kind == 'delta')}


def member(admin, base, label, key, *, department=None, roles=None):
    role = roles or [data(admin, 'POST', '/roles', 201, json={
        'name': label + str(uuid4()), 'permissions': ['chat:use', 'knowledge:read', 'faq:read']})['id']]
    user = data(admin, 'POST', '/users', 201, json={
        'username': label + str(uuid4()), 'display_name': label, 'password': key,
        'department_id': department, 'role_ids': role})
    client = httpx.Client(base_url=base, timeout=180)
    client._demo_identity = {'label': label, 'user_id': user['id'], 'department_id': department, 'roles': role}
    login = data(client, 'POST', '/auth/login', json={'username': user['username'], 'password': key})
    client.headers['Authorization'] = 'Bearer ' + login['access_token']
    return client, user


def import_doc(client, settings, title, content, acl):
    task = data(client, 'POST', '/documents/import', 202,
                headers={'Idempotency-Key': str(uuid4())},
                files={'files': (title + '.txt', content.encode(), 'text/plain')},
                data={'acl': json.dumps(acl)})['items'][0]
    assert ImportWorker(settings).run_once(task_id=task['id'])
    ready = data(client, 'GET', '/tasks/' + task['id'])
    assert ready['status'] == 'ready', ready
    return task['document_id']


def detail(client, doc):
    return data(client, 'GET', '/documents/' + doc)


def retrieval_assessment(settings, result, question, document, version, key_sentence, k=5):
    with connect(settings) as db:
        audit = db.execute('SELECT retrieval FROM chat_turns WHERE request_id=%s', (result['meta']['request_id'],)).fetchone()['retrieval']
    candidates = audit.get('candidates', [])
    expected = {'document_id': document, 'document_version': version, 'key_sentence': key_sentence}
    with connect(settings) as db:
        source = db.execute('SELECT body FROM knowledge_document_versions WHERE document_id=%s AND version=%s', (document, version)).fetchone()
    key_sentence_in_expected_source = bool(source and key_sentence in (source['body'] or ''))
    ranks = [{'rank': index + 1, 'document_id': row.get('document_id'), 'document_version': row.get('document_version'),
              'expected_resource': row.get('document_id') == document and row.get('document_version') == version,
              'candidate_text_available': False} for index, row in enumerate(candidates)]
    retrieved = any(row['expected_resource'] for row in ranks[:k])
    citations = result['citations']
    correct = sum(row.get('document_id') == document and row.get('document_version') == version for row in citations)
    return {'question': question, 'expected': expected, 'k': k, 'relevant_resources': 1,
            'recalled_resources': int(retrieved), 'resource_recall_at_k': int(retrieved), 'ranked_candidates': ranks,
            'expected_source_body_contains_key_sentence': key_sentence_in_expected_source,
            'supporting_sentence_retrieval': None, 'retrieval': audit,
            'citation_source_correct': correct, 'citation_count': len(citations),
            'citation_source_correctness': correct / len(citations) if citations else None,
            'answer_correctness': None, 'answer_support': None, 'actual_chat': 'unavailable'}


def finance(admin, settings, base, key):
    run_tag = str(uuid4())
    hr = data(admin, 'POST', '/departments', 201, json={'name': '演示人力资源-' + run_tag})
    child = data(admin, 'POST', '/departments', 201, json={'name': '演示人力子部门-' + run_tag, 'parent_id': hr['id']})
    management = data(admin, 'POST', '/roles', 201, json={'name': '演示管理层-' + run_tag, 'permissions': ['knowledge:read', 'chat:use', 'faq:read']})
    clients = []
    a, au = member(admin, base, 'A业务', key); clients.append(a)
    b, bu = member(admin, base, 'B人资', key, department=hr['id']); clients.append(b)
    c, cu = member(admin, base, 'C管理', key, roles=[management['id']]); clients.append(c)
    d, du = member(admin, base, 'D个人', key); clients.append(d)
    e, eu = member(admin, base, 'E普通', key); clients.append(e)
    h, hu = member(admin, base, 'H子部门', key, department=child['id']); clients.append(h)
    travel = import_doc(admin, settings, '差旅报销标准',
                        '差旅报销标准：演示城市住宿每日上限为680元，报销需提交行程单和发票。', {'global': True})
    sensitive = import_doc(admin, settings, '高管薪酬与股权激励细则',
                           '高管薪酬与股权激励细则：演示激励系数为7.5，审批人为人力资源负责人。',
                           {'department_ids': [hr['id']], 'role_ids': [management['id']]})
    private = import_doc(admin, settings, '个人差旅补充', 'D个人专属差旅补充：演示补贴为83元。', {'user_ids': [du['id']]})
    empty = import_doc(admin, settings, '默认拒绝资料', '默认拒绝的演示正文，不应出现在普通读取中。', {})
    matrix = []
    for label, client, doc, allowed in [('global A', a, travel, True), ('department B', b, sensitive, True),
            ('role C', c, sensitive, True), ('personal D', d, private, True), ('personal E', e, private, False),
            ('no inheritance H', h, sensitive, False), ('sensitive A', a, sensitive, False), ('admin no implicit ACL', admin, empty, False)]:
        for suffix in ('', '/chunks', '/download'):
            request(client, 'GET', '/documents/' + doc + suffix, 200 if allowed else 404)
        matrix.append({'identity': label, 'document': doc, 'allowed': allowed, 'entrypoints': ['detail', 'chunks', 'download']})
    assert empty in {item['id'] for item in data(admin, 'GET', '/documents?view=manage')['items']}
    question = '差旅报销住宿每日上限是多少元？'
    answered = ask(a, question)
    assert answered['done']['evidence_status'] == 'used'
    cited = answered['citations'][0]
    assert cited['document_id'] == travel
    request(a, 'GET', '/citations/' + cited['id'])
    sensitive_question = '高管薪酬与股权激励系数是多少？'
    sensitive_answer = ask(b, sensitive_question)
    row = detail(b, sensitive)
    evaluation = [retrieval_assessment(settings, answered, question, travel, detail(a, travel)['published_version'], '住宿每日上限为680元'),
                  retrieval_assessment(settings, sensitive_answer, sensitive_question, sensitive, row['published_version'], '演示激励系数为7.5')]
    checkpoint('finance_retrieval', evaluation)
    data(admin, 'PUT', '/documents/' + sensitive + '/acl', json={'revision': row['revision'], 'global': False, 'department_ids': [], 'role_ids': [], 'user_ids': []})
    revoked_citations = [citation for citation in sensitive_answer['citations'] if citation.get('document_id') == sensitive]
    assert revoked_citations, sensitive_answer
    for citation in revoked_citations:
        request(b, 'GET', '/citations/' + citation['id'], 404)
    history = data(b, 'GET', '/chat/conversations/' + sensitive_answer['meta']['conversation_id'])
    assert history['messages'][0]['answer'] == '该回答所依据的资料已不可用'
    followup = ask(b, '刚才的系数是多少？', conversation_id=sensitive_answer['meta']['conversation_id'])
    assert followup['done']['evidence_status'] == 'insufficient'
    assert followup['citations'] == []
    assert '7.5' not in followup['answer']
    current = detail(admin, travel)
    revised = data(admin, 'PUT', '/documents/' + travel + '/content', 202, json={
        'revision': current['revision'], 'content': '差旅报销标准：演示城市住宿每日上限改为720元，提交行程单和发票。'})['items'][0]
    assert detail(a, travel)['published_version'] == current['published_version']
    assert ImportWorker(settings).run_once(task_id=revised['id'])
    updated = detail(a, travel)
    assert updated['published_version'] != current['published_version'] and '720' in updated['content']
    request(a, 'GET', '/citations/' + cited['id'], 404)
    downloaded = request(a, 'GET', '/documents/' + travel + '/download')
    assert downloaded.content.decode() == updated['content']
    result = {'evaluation': evaluation, 'acl_matrix': matrix, 'travel_document': travel, 'sensitive_document': sensitive,
              'private_document': private, 'empty_document': empty, 'answer': answered,
              'revoked_history_placeholder': history['messages'][0]['answer'], 'followup': followup,
              'versions': [current['published_version'], updated['published_version']],
              'download_sha256': hashlib.sha256(downloaded.content).hexdigest(),
              'scope_identities': {'A': au['id'], 'B': bu['id'], 'C': cu['id'], 'D': du['id'], 'E': eu['id'], 'H': hu['id']},
              'ui_acl': {'hr_department_id': hr['id'], 'management_role_id': management['id'], 'private_user_id': du['id']},
              'ui_documents': [
                  {'filename': '差旅报销标准.txt', 'content': '差旅报销标准：演示城市住宿每日上限为680元，报销需提交行程单和发票。', 'acl': {'global': True}},
                  {'filename': '高管薪酬与股权激励细则.txt', 'content': '高管薪酬与股权激励细则：演示激励系数为7.5，审批人为人力资源负责人。', 'acl': {'global': False}},
                  {'filename': '个人差旅补充.txt', 'content': 'D个人专属差旅补充：演示补贴为83元。', 'acl': {'global': False}},
                  {'filename': '默认拒绝资料.txt', 'content': '默认拒绝的演示正文，不应出现在普通读取中。', 'acl': {'global': False}}]}
    for client in clients:
        client.close()
    return result


def seed_week(admin, settings, base, key, dataset):
    departments = {ref['department_ref']: data(admin, 'POST', '/departments', 201,
                   json={'name': ref['label']})['id'] for ref in dataset['identity_bindings']['departments']}
    bindings = {}
    for ref in dataset['identity_bindings']['actors']:
        client, user = member(admin, base, ref['actor_ref'], key, department=departments[ref['department_ref']])
        client.close()
        bindings[ref['actor_ref']] = user['id']
    mapping = []
    with connect(settings) as db:
        conversations = {}
        for row in dataset['records']:
            owner = bindings[row['actor_ref']]
            if owner not in conversations:
                conversations[owner] = str(uuid4())
                db.execute('INSERT INTO chat_conversations(id,owner_id) VALUES (%s,%s)', (conversations[owner], owner))
            identity = str(uuid4())
            db.execute('INSERT INTO chat_turns(request_id,owner_id,conversation_id,client_request_id,idempotency_key,'
                       'request_fingerprint,message_id,question,identity_snapshot,state,result_status,accepted_at) '
                       "VALUES (%s,%s,%s,%s,%s,'fixture',%s,%s,%s,'completed','insufficient',%s)",
                       (identity, owner, conversations[owner], row['event_id'], row['idempotency_key'], str(uuid4()),
                        row['question'], Jsonb({'fixture': True, 'dataset': dataset['dataset'], 'version': dataset['version'],
                                              'event_id': row['event_id'], 'source_kind': row['source_kind']}),
                        datetime.fromisoformat(row['occurred_at'])))
            mapping.append({'fixture_id': row['id'], 'stored_request_id': identity, 'real_http_request': False})
    return departments, bindings, mapping


def measure(client, question, samples=5):
    values, paths, cache_hits, errors = [], [], [], []
    for sample in range(samples):
        start = monotonic()
        try:
            result = ask(client, question)
            values.append(round(monotonic() - start, 6))
            path = result['meta'].get('path')
            paths.append(path)
            cache_hits.append(result['done'].get('cache_hit'))
        except Exception as exc:
            errors.append({'sample': sample, 'type': type(exc).__name__, 'message': str(exc)[:300]})
    ordered = sorted(values)
    from math import ceil
    percentile = lambda fraction: ordered[ceil(len(ordered) * fraction) - 1] if ordered else None
    grouped = {}
    for path, seconds, cache_hit in zip(paths, values, cache_hits):
        grouped.setdefault(str(path), {'seconds': [], 'cache_hits': []})
        grouped[str(path)]['seconds'].append(seconds)
        grouped[str(path)]['cache_hits'].append(cache_hit)
    return {'seconds': values, 'first_observed': values[0] if values else None, 'subsequent': values[1:],
            'p50': percentile(.5), 'p95': percentile(.95), 'paths': paths, 'by_path': grouped,
            'cache_hits': cache_hits, 'errors': errors, 'concurrency': 1,
            'cache_state': 'application process warm; OS/provider caches not flushed'}


def customer(admin, settings, base, key, dataset, fixture):
    owner = data(admin, 'GET', '/auth/me')['id']
    departments, bindings, mapping = seed_week(admin, settings, base, key, dataset)
    allowed_department = departments['dept_customer_service_fresh']
    data(admin, 'PUT', '/users/' + owner + '/operation-scope', json={
        'revision': 0, 'user_ids': [owner], 'department_ids': [allowed_department]})
    source = import_doc(admin, settings, '生鲜破损退款说明',
                        '生鲜破损申请退款（虚构演示制度）：收到破损水果后，在订单售后入口提交退款申请，填写破损情况并提交照片，由客服人工审核。此规则仅用于演示，不是实际经营政策。', {'global': True})
    source_question = '破损水果退款申请应提交什么资料，由谁审核？'
    source_result = ask(admin, source_question)
    evaluation = retrieval_assessment(settings, source_result, source_question, source, detail(admin, source)['published_version'], '填写破损情况并提交照片，由客服人工审核')
    checkpoint('customer_retrieval', evaluation)
    config = data(admin, 'POST', '/faq-mining/configs', 201, json={
        'name': '冻结生鲜破损退款一周', 'user_ids': [], 'department_ids': [allowed_department],
        'interval_minutes': 60, 'window_days': 7, 'min_frequency': 50, 'semantic_threshold': 0.89})
    end = datetime.fromisoformat(dataset['window']['as_of'])
    worker = MiningWorker(settings, clock=lambda: end)
    # Controlled fixture clock: API uses wall time, while this schedule is fixed to the dataset week.
    with connect(settings) as db:
        db.execute('UPDATE faq_mining_configs SET next_run_at=%s WHERE id=%s', (end, config['id']))
    assert worker.schedule_due() == 1 and worker.schedule_due() == 0
    jobs = data(admin, 'GET', '/faq-mining/jobs')['items']
    scheduled = next(job for job in jobs if job['config_id'] == config['id'])
    assert worker.run_once(job_id=scheduled['id'])
    job = data(admin, 'GET', '/faq-mining/jobs/' + scheduled['id'])
    assert job['status'] == 'succeeded', job
    candidates = [item for item in data(admin, 'GET', '/faq-mining/candidates')['items'] if item['config_id'] == config['id']]
    positive_ids = {item['stored_request_id'] for item, row in zip(mapping, dataset['records']) if row['case_kind'] == 'positive'}
    observed_ids = set().union(*(set(item['member_request_ids']) for item in candidates))
    clustering = {'threshold': .89, 'min_frequency': 50, 'expected_positive': 51,
                  'observed_candidates': len(candidates), 'true_positive': len(observed_ids & positive_ids),
                  'false_positive': len(observed_ids - positive_ids), 'missed_positive': len(positive_ids - observed_ids),
                  'candidates': candidates}
    checkpoint('mining', {'clustering': clustering, 'scheduled_job': job, 'fixture_mapping': mapping})
    manual = data(admin, 'POST', '/faq-mining/jobs', 202, headers={'Idempotency-Key': 'issue17-manual'}, json={'config_id': config['id']})
    replay = data(admin, 'POST', '/faq-mining/jobs', 202, headers={'Idempotency-Key': 'issue17-manual'}, json={'config_id': config['id']})
    assert manual['id'] == replay['id']
    with connect(settings) as db:
        db.execute('UPDATE faq_mining_jobs SET window_start=%s,window_end=%s WHERE id=%s',
                   (datetime.fromisoformat(dataset['window']['start_inclusive']), end, manual['id']))
    assert worker.run_once(job_id=manual['id'])
    manual = data(admin, 'GET', '/faq-mining/jobs/' + manual['id'])
    checkpoint('manual_job', manual)
    after = [item for item in data(admin, 'GET', '/faq-mining/candidates')['items'] if item['config_id'] == config['id']]
    assert [item['frequency'] for item in after] == [item['frequency'] for item in candidates]
    faq_body = {'revision': 0, 'question': dataset['intent_definition']['canonical_question'],
                'answer': '演示制度：在订单售后入口提交退款申请，填写破损情况并提交照片，等待客服人工审核。',
                'variants': [], 'acl': {'user_ids': [owner]},
                'source_refs': [{'document_id': source, 'document_version': detail(admin, source)['published_version']}]}
    assert len(after) == 1 and after[0]['frequency'] == 51, clustering
    assert clustering['true_positive'] == 51 and clustering['false_positive'] == 0 and clustering['missed_positive'] == 0, clustering
    candidate = after[0]
    reviewed = data(admin, 'PUT', '/faq-mining/candidates/' + candidate['id'], json={
        'revision': candidate['revision'], 'question': faq_body['question'], 'answer': faq_body['answer']})
    faq_body.update(candidate_id=candidate['id'], candidate_revision=reviewed['revision'])
    request(admin, 'PUT', '/faq-mining/candidates/' + candidate['id'], 409, json={
        'revision': candidate['revision'], 'question': faq_body['question'], 'answer': faq_body['answer']})
    faq = data(admin, 'POST', '/faqs', 201, json=faq_body)
    calls_before = fixture.state.calls()
    exact = ask(admin, faq_body['question'])
    assert exact['meta']['path'] == 'faq_exact' and fixture.state.calls() == calls_before
    # Clear only FAQ answer-locator rows for this published FAQ; this is an application-cache cold probe,
    # not an OS or provider cache flush. Repeated requests then measure locator-hot exact lookup.
    with connect(settings) as db:
        db.execute('DELETE FROM faq_answer_cache WHERE faq_id=%s', (faq['id'],))
    exact_cold = measure(admin, faq_body['question'], samples=1)
    exact_warm = measure(admin, faq_body['question'])
    semantic_probe = measure(admin, '到货水果坏损，要怎样办理退款申请手续？')
    rag_probe = measure(admin, '退款申请提交照片后由谁审核？')
    performance = {'exact_application_cold': exact_cold, 'exact_locator_warm': exact_warm,
                   'semantic_probe': semantic_probe, 'semantic_observed': all(path == 'faq_semantic' for path in semantic_probe['paths']),
                   'rag_probe': rag_probe, 'rag_observed': all(path == 'retrieval' for path in rag_probe['paths'])}
    outsider, _ = member(admin, base, '无FAQ权限范围', key)
    request(outsider, 'GET', '/faqs/' + faq['id'], 404)
    forbidden = ask(outsider, faq_body['question'])
    assert forbidden['meta']['path'] != 'faq_exact'
    outsider.close()
    source_row = detail(admin, source)
    data(admin, 'PUT', '/documents/' + source + '/acl', json={'revision': source_row['revision'], 'global': False})
    independent = data(admin, 'GET', '/faqs/' + faq['id'])
    assert independent['answer'] and independent['source_refs'] == []
    exact_after_revoke = ask(admin, faq_body['question'])
    assert exact_after_revoke['meta']['path'] == 'faq_exact'
    # Complete retrieval with a new unrelated authorized snapshot creates a real gap without Chat.
    customs = '水果进口清关延误，具体应该如何处理？'
    gap_ask = ask(admin, customs)
    gaps = data(admin, 'GET', '/knowledge-gaps')['items']
    gap = next(item for item in gaps if item['question'] == customs)
    task = data(admin, 'POST', '/knowledge-gaps/' + gap['id'] + '/tasks', json={'assignee_id': owner})
    same = data(admin, 'POST', '/knowledge-gaps/' + gap['id'] + '/tasks', json={'assignee_id': owner})
    assert same['id'] == task['id']
    solution = import_doc(admin, settings, '清关延误处理演示补文',
                          '水果进口清关延误，具体应该如何处理？演示流程：联系承运商取得海关补件通知，核对商业发票和装箱单，由报关负责人提交补件并跟踪放行。', {'global': True})
    published = detail(admin, solution)
    current_task = data(admin, 'GET', '/knowledge-gap-tasks/' + task['id'])
    data(admin, 'PUT', '/knowledge-gap-tasks/' + task['id'], json={
        'revision': current_task['revision'], 'assignee_id': owner, 'status': 'in_progress',
        'document_id': solution, 'document_version': published['published_version'], 'note': '虚构演示补文已发布，按原问题复验'})
    verification = data(admin, 'POST', '/knowledge-gap-tasks/' + task['id'] + '/verify',
                        headers={'Idempotency-Key': 'issue17-verify'}, json={})
    assert verification['status'] == 'passed', verification
    assert data(admin, 'GET', '/knowledge-gaps/' + gap['id'])['status'] == 'resolved'
    data(admin, 'PUT', '/documents/' + solution + '/acl', json={'revision': published['revision'], 'global': False, 'department_ids': [], 'role_ids': [], 'user_ids': []})
    ask(admin, customs)
    assert data(admin, 'GET', '/knowledge-gaps/' + gap['id'])['status'] == 'reopened'
    return {'clustering': clustering, 'bindings': bindings, 'fixture_mapping': mapping,
            'scheduled_job': job, 'manual_job': manual, 'replay_no_duplicate_frequency': True,
            'faq': faq, 'exact': exact, 'independent_after_source_revoke': independent,
            'exact_after_source_revoke': exact_after_revoke, 'performance': performance,
            'gap': {'question_result': gap_ask, 'task': task, 'verification': verification, 'final_status': 'reopened'},
            'ui_context': {'faq_question': faq_body['question'], 'source': source}}


@contextmanager
def server(settings):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    instance = uvicorn.Server(uvicorn.Config(create_app(settings), host='127.0.0.1', port=port, log_level='error'))
    thread = Thread(target=instance.run)
    thread.start()
    try:
        deadline = monotonic() + 20
        while not instance.started and thread.is_alive() and monotonic() < deadline:
            sleep(.02)
        assert instance.started
        yield f'http://127.0.0.1:{port}'
    finally:
        instance.should_exit = True
        thread.join(15)
        assert not thread.is_alive()


def ui_probe(base, username, key, report, report_context, settings):
    from playwright.sync_api import sync_playwright, expect
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    vite = Path(os.environ.get('DEMO_VITE_ROOT', str(ROOT / 'web'))) / 'node_modules/vite/bin/vite.js'
    process = subprocess.Popen(['node', str(vite), '--host', '127.0.0.1', '--port', str(port), '--strictPort'],
                               cwd=ROOT / 'web', env={**os.environ, 'API_PROXY_TARGET': base},
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        with httpx.Client() as probe:
            deadline = monotonic() + 30
            while monotonic() < deadline:
                try:
                    if probe.get(f'http://127.0.0.1:{port}').status_code == 200:
                        break
                except httpx.ConnectError:
                    sleep(.1)
            else:
                raise RuntimeError('Vite did not start')
        with sync_playwright() as pw, ExitStack() as resources:
            browser = resources.enter_context(closing(pw.chromium.launch(channel='msedge', headless=True)))
            page = browser.new_page(viewport={'width': 1440, 'height': 1100})
            page.goto(f'http://127.0.0.1:{port}')
            page.get_by_placeholder('请输入账号').fill(username)
            page.get_by_placeholder('请输入密码').fill(key)
            page.get_by_role('button', name='登录', exact=True).click()
            page.get_by_role('menuitem', name='知识维护', exact=True).click()
            import_calls = []
            with tempfile.TemporaryDirectory(prefix='issue17-ui-') as directory:
                from pathlib import Path as LocalPath
                if 'finance' not in report_context:
                    raise RuntimeError('UI path requires the finance flow so it can import the canonical four finance resources')
                finance_docs = report_context['finance']['ui_documents']
                paths = []
                for item in finance_docs:
                    path = LocalPath(directory) / item['filename']
                    path.write_text(item['content'], encoding='utf-8')
                    paths.append(str(path))
                # The UI uploader sends one HTTP task per selected file; record single and batch
                # interaction separately while the four canonical finance resources remain intact.
                one_path, *batch_paths = paths
                page.get_by_label('选择文件').nth(0).set_input_files(one_path)
                with page.expect_response(lambda response: response.url.endswith('/api/documents/import') and response.request.method == 'POST') as one_response:
                    page.get_by_role('button', name='提交待处理文件').click()
                assert one_response.value.status == 202
                one_task = one_response.value.json()['items'][0]
                import_calls.append({'mode': 'single', 'filename': LocalPath(one_path).name, 'request_id': one_response.value.headers.get('x-request-id'), 'status': 202, 'task': one_task})
                assert ImportWorker(settings).run_once(task_id=one_task['id'])
                batch_responses = []
                def collect_import(response):
                    if response.url.endswith('/api/documents/import') and response.request.method == 'POST':
                        batch_responses.append(response)
                page.on('response', collect_import)
                resources.callback(page.remove_listener, 'response', collect_import)
                page.get_by_label('选择文件').nth(0).set_input_files(batch_paths)
                page.get_by_role('button', name='提交待处理文件').click()
                deadline = monotonic() + 120
                while len(batch_responses) < 3 and monotonic() < deadline:
                    page.wait_for_timeout(100)
                assert len(batch_responses) == 3
                expect(page.locator('.import-path').filter(has_text='差旅报销标准.txt').first).to_be_visible()
                expect(page.locator('.import-path').filter(has_text='高管薪酬与股权激励细则.txt').first).to_be_visible()
                expect(page.locator('.import-path').filter(has_text='个人差旅补充.txt').first).to_be_visible()
                expect(page.locator('.import-path').filter(has_text='默认拒绝资料.txt').first).to_be_visible()
                page.remove_listener('response', collect_import)
                imported_tasks = [one_task]
                for batch_response in batch_responses:
                    assert batch_response.status == 202
                    task = batch_response.json()['items'][0]
                    imported_tasks.append(task)
                    import_calls.append({'mode': 'batch', 'filename': task.get('filename'), 'request_id': batch_response.headers.get('x-request-id'), 'status': 202, 'task': task})
                    assert ImportWorker(settings).run_once(task_id=task['id'])
                ui_admin = httpx.Client(base_url=base + '/api', timeout=180)
                resources.callback(ui_admin.close)
                ui_login = data(ui_admin, 'POST', '/auth/login', json={'username': username, 'password': key})
                ui_admin.headers['Authorization'] = 'Bearer ' + ui_login['access_token']
                ui_acl = report_context['finance']['ui_acl']
                acl_payloads = [
                    {'global': True},
                    {'global': False, 'department_ids': [ui_acl['hr_department_id']], 'role_ids': [ui_acl['management_role_id']], 'user_ids': []},
                    {'global': False, 'department_ids': [], 'role_ids': [], 'user_ids': [ui_acl['private_user_id']]},
                    {'global': False, 'department_ids': [], 'role_ids': [], 'user_ids': []},
                ]
                for item, task, acl in zip(finance_docs, imported_tasks, acl_payloads):
                    ready = data(ui_admin, 'GET', '/tasks/' + task['id'])
                    assert ready['status'] == 'ready'
                    visible_manage = data(ui_admin, 'GET', '/documents?view=manage')['items']
                    row = next(row for row in visible_manage if row['id'] == task['document_id'])
                    data(ui_admin, 'PUT', '/documents/' + task['document_id'] + '/acl', json={'revision': row['revision'], **acl})
                    item['task_id'] = task['id']; item['document_id'] = task['document_id']; item['status'] = ready['status']
                    visible_manage = data(ui_admin, 'GET', '/documents?view=manage')['items']
                    assert any(row['id'] == task['document_id'] for row in visible_manage), 'empty-ACL resource must remain visible to admin in manage view'
                    item['visible_in_manage_view'] = True
                ui_admin.close()
                page.reload()
                page.get_by_role('menuitem', name='知识问答', exact=True).click()
            prompt = page.get_by_placeholder('例如：AX-100 何时清洁？')
            question = '差旅报销住宿每日上限是多少元？'
            prompt.fill(question)
            with page.expect_response(lambda response: response.url.endswith('/api/chat') and response.request.method == 'POST') as response:
                page.get_by_role('button', name='发送问题', exact=True).click()
            assert response.value.status == 200
            expect(page.get_by_text('回答完成', exact=True)).to_be_visible(timeout=60000)
            expect(page.locator('.markdown-answer')).to_contain_text('AX-100')
            citation_buttons = page.locator('.citations').get_by_role('button').filter(has_text='差旅报销标准')
            found_current_source = False
            for index in range(citation_buttons.count()):
                citation_buttons.nth(index).click()
                source_text = page.locator('.source-chunk').inner_text(timeout=60000)
                if '680' in source_text:
                    found_current_source = True
                    break
                page.keyboard.press('Escape')
            assert found_current_source, 'current finance import citation was not visible'
            page.keyboard.press('Escape')
            screenshot = report.with_suffix('.png')
            page.screenshot(path=str(screenshot), full_page=True)
            customer_probe = None
            if 'customer' in report_context:
                page.get_by_role('button', name='新建会话', exact=True).click()
                faq_question = report_context['customer']['ui_context']['faq_question']
                prompt.fill(faq_question)
                with page.expect_response(lambda item: item.url.endswith('/api/chat') and item.request.method == 'POST') as faq_response:
                    page.get_by_role('button', name='发送问题', exact=True).click()
                assert faq_response.value.status == 200
                expect(page.get_by_text('回答完成', exact=True)).to_be_visible(timeout=60000)
                expect(page.get_by_text('FAQ 精确直答', exact=False).first).to_be_visible()
                expect(page.get_by_text('等待客服人工审核', exact=False).first).to_be_visible()
                faq_screenshot = report.with_name(report.stem + '-faq.png')
                page.screenshot(path=str(faq_screenshot), full_page=True)
                customer_probe = {'question': faq_question, 'request_id': faq_response.value.headers.get('x-request-id'),
                                  'status': 200, 'new_conversation': True, 'real_http_request': True,
                                  'outside_frozen_window': True, 'path': 'faq_exact', 'screenshot': str(faq_screenshot)}
            ui_result = {'request_id': response.value.headers.get('x-request-id'), 'http_status': response.value.status,
                         'question': question, 'chat_result_visible': True, 'screenshot': str(screenshot),
                         'single_and_batch_imports': import_calls, 'acl_ui_workflow': 'partial: import via UI, ACL assigned via authenticated HTTP', 'acl_set_via_ui': False,
                         'acl_assigned_via_http': True,
                         'ui_acl_management_capability': 'not exposed in import UI; ACL was assigned through authenticated HTTP after UI import'}
            ui_result['customer_faq_ui_probe'] = customer_probe
            return ui_result
    finally:
        process.terminate()
        process.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--flow', choices=['finance', 'customer', 'both'], default='both')
    parser.add_argument('--report', type=Path, default=ROOT / '.local/business-demo-evidence.json')
    parser.add_argument('--ui', action='store_true')
    args = parser.parse_args()
    global REPORT_PATH
    REPORT_PATH = args.report
    dsn = os.environ['TEST_DATABASE_URL']
    assert conninfo_to_dict(dsn)['dbname'] == 'knowledge_t05_test', 'Exclusive disposable knowledge_t05_test only'
    dataset = json.loads(DATASET.read_text(encoding='utf-8'))
    args.report.parent.mkdir(parents=True, exist_ok=True)
    with ChatProtocolServer() as fixture:
        settings = Settings(database_url=dsn, jwt_secret=secrets.token_urlsafe(48), _env_file=None,
                            embedding_base_url='http://127.0.0.1:18081/v1', embedding_model='bge-m3', embedding_dimension=1024,
                            chat_base_url=fixture.base_url, chat_model='chat-protocol-fixture',
                            model_endpoint_allowlist=f'http://127.0.0.1:18081/v1/embeddings,{fixture.endpoint}',
                            knowledge_tokenizer_path=os.environ['KNOWLEDGE_TOKENIZER_PATH'])
        migrate(settings)
        with connect(settings) as db:
            db.execute('TRUNCATE users, roles, departments, knowledge_bases CASCADE')
            db.execute("INSERT INTO knowledge_bases(id) VALUES ('default')")
            db.execute('TRUNCATE model_settings_history,model_settings,model_effective_versions')
        username, key = 'issue17-' + str(uuid4()), secrets.token_urlsafe(24)
        bootstrap_admin(settings, username, key, '交付业务演示管理员')
        baseline = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
        dirty = bool(subprocess.check_output(['git', 'diff', '--name-only', 'HEAD'], cwd=ROOT, text=True).strip())
        report = {'fixture': True, 'source_baseline': baseline, 'tracked_worktree_dirty': dirty,
                  'dataset_sha256': hashlib.sha256(DATASET.read_bytes()).hexdigest(),
                  'dataset_window': dataset['window'], 'actual_chat': {'status': 'unavailable', 'answer_quality': None, 'usage': None},
                  'chat_protocol_fixture': True, 'embedding': {'model': 'bge-m3', 'dimension': 1024},
                  'quality': {'answer_correctness': None, 'citation_answer_support': None, 'real_chat_latency': None}}
        with server(settings) as url, httpx.Client(base_url=url + '/api', timeout=180) as admin:
            login = data(admin, 'POST', '/auth/login', json={'username': username, 'password': key})
            admin.headers['Authorization'] = 'Bearer ' + login['access_token']
            if args.flow in {'finance', 'both'}:
                report['finance'] = finance(admin, settings, url + '/api', key)
                checkpoint('finance_completed', report['finance'])
            if args.flow in {'customer', 'both'}:
                report['customer'] = customer(admin, settings, url + '/api', key, dataset, fixture)
                checkpoint('customer_completed', report['customer'])
            if args.ui:
                report['ui'] = ui_probe(url, username, key, args.report, report, settings)
                checkpoint('ui', report['ui'])
        report['http_trace'] = TRACE
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
        print(json.dumps({'report': str(args.report), 'http_requests': len(TRACE),
                          'clustering': {key: value for key, value in report.get('customer', {}).get('clustering', {}).items() if key != 'candidates'}}, ensure_ascii=False))


if __name__ == '__main__':
    main()
