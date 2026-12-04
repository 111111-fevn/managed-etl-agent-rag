"""Knowledge-gap closure through HTTP, real PostgreSQL and local BGE retrieval."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from fastapi.testclient import TestClient

from test_chat_http import (settings, database, clean, admin, chat_server, member,
                            ask, events, import_document, create)
from knowledge_platform.app import create_app
from knowledge_platform.knowledge.worker import ImportWorker
from knowledge_platform.db import connect


def own_scope(admin):
    owner = admin.get('/api/auth/me').json()['id']
    response = admin.put(f'/api/users/{owner}/operation-scope',
                         json={'user_ids': [owner], 'revision': 0})
    assert response.status_code == 200, response.text
    return owner


def test_gap_is_idempotently_tasked_and_resolved_only_by_original_question_retrieval(admin, database):
    owner = own_scope(admin)
    original_document_id = import_document(admin)
    key, client_id = str(uuid4()), str(uuid4())
    response = ask(admin, '清关材料需要哪些', key=key, client_request_id=client_id)
    assert events(response)[-1][1]['evidence_status'] == 'insufficient'
    assert ask(admin, '清关材料需要哪些', key=key, client_request_id=client_id).status_code == 200
    listing = admin.get('/api/knowledge-gaps')
    assert listing.status_code == 200, listing.text
    gap = listing.json()['items'][0]
    assert gap['frequency'] == 1
    assert gap['evaluation_version'] == 'evidence-sufficiency-v2'
    assert gap['score_type'] == 'vector_raw_similarity'
    assert '概率' in gap['score_explanation']

    def task():
        with TestClient(create_app(database)) as client:
            client.headers.update(admin.headers)
            result = client.post(f"/api/knowledge-gaps/{gap['id']}/tasks", json={'assignee_id': owner})
            assert result.status_code == 200, result.text
            return result.json()
    with ThreadPoolExecutor(max_workers=2) as executor:
        tasks = list(executor.map(lambda _: task(), range(2)))
    assert tasks[0]['id'] == tasks[1]['id']
    task_id = tasks[0]['id']
    failed = admin.post(f'/api/knowledge-gap-tasks/{task_id}/verify', headers={'Idempotency-Key': 'before'}, json={})
    assert failed.status_code == 409  # A published solution version is required.
    original_document = admin.get(f'/api/documents/{original_document_id}').json()
    task_row = admin.get(f'/api/knowledge-gap-tasks/{task_id}').json()
    linked = admin.put(f'/api/knowledge-gap-tasks/{task_id}', json={
        'revision': task_row['revision'], 'assignee_id': owner, 'status': 'in_progress',
        'document_id': original_document_id, 'document_version': original_document['published_version']})
    assert linked.status_code == 200, linked.text
    insufficient = admin.post(f'/api/knowledge-gap-tasks/{task_id}/verify',
                              headers={'Idempotency-Key': 'wrong-document'}, json={})
    assert insufficient.status_code == 200, insufficient.text
    assert insufficient.json()['status'] == 'insufficient'
    assert admin.get(f"/api/knowledge-gaps/{gap['id']}").json()['status'] != 'resolved'

    response = admin.post('/api/documents', headers={'Idempotency-Key': str(uuid4())}, json={
        'title': '清关材料清单', 'content': '清关材料需要商业发票、装箱单和报关委托书。', 'acl': {'global': True}})
    assert response.status_code == 202, response.text
    imported = response.json()['items'][0]
    ImportWorker(database).run_once(task_id=imported['id'])
    document = admin.get(f"/api/documents/{imported['document_id']}").json()
    task_row = admin.get(f'/api/knowledge-gap-tasks/{task_id}').json()
    linked = admin.put(f'/api/knowledge-gap-tasks/{task_id}', json={
        'revision': task_row['revision'], 'assignee_id': owner, 'status': 'in_progress',
        'document_id': document['id'], 'document_version': document['published_version'], 'note': '已发布补文'})
    assert linked.status_code == 200, linked.text
    # Changing today's default must not replace the original gap's frozen rule.
    from knowledge_platform.chat.evidence import SufficiencyPolicy
    admin.app.state.chat_service.policy = SufficiencyPolicy(min_authorized_evidence=100)
    verified = admin.post(f'/api/knowledge-gap-tasks/{task_id}/verify',
                          headers={'Idempotency-Key': 'after'}, json={})
    assert verified.status_code == 200, verified.text
    assert verified.json()['status'] == 'passed'
    assert verified.json()['policy']['min_authorized_evidence'] == 1
    admin.app.state.chat_service.policy = SufficiencyPolicy()
    assert verified.json()['solution']['document_version'] == document['published_version']
    assert admin.get(f"/api/knowledge-gaps/{gap['id']}").json()['status'] == 'resolved'
    assert admin.post(f'/api/knowledge-gap-tasks/{task_id}/verify',
                      headers={'Idempotency-Key': 'after'}, json={}).json()['id'] == verified.json()['id']
    assert admin.get(f'/api/knowledge-gap-tasks/{task_id}').json()['status'] == 'resolved'

    # Removing the actual solution makes a new complete, insufficient retrieval reopen it.
    changed = admin.put(f"/api/documents/{document['id']}/acl", json={
        'revision': document['revision'], 'global': False})
    assert changed.status_code == 200, changed.text
    assert events(ask(admin, '清关材料需要哪些'))[-1][1]['evidence_status'] == 'insufficient'
    assert admin.get(f"/api/knowledge-gaps/{gap['id']}").json()['status'] == 'reopened'
    # A new app instance reads the same durable history, with source ACL pruning.
    with TestClient(create_app(database)) as restarted:
        restarted.headers.update(admin.headers)
        detail = restarted.get(f'/api/knowledge-gap-tasks/{task_id}')
        assert detail.status_code == 200
        assert document['id'] not in detail.text
        assert document['published_version'] not in detail.text
        assert len(detail.json()['verifications']) == 2
    with connect(database) as db:
        # No verification ever creates a chat model call.
        calls = db.execute("SELECT count(*) AS n FROM chat_model_calls WHERE kind='chat' AND outcome<>'no_call'").fetchone()['n']
        assert calls == 0


def test_scope_precedes_counts_pagination_and_current_access(admin, database, member):
    import_document(admin)
    department = create(admin, 'departments', name=f'运营范围-{uuid4()}')
    first, first_user = member(['chat:use', 'knowledge:read'], department=department['id'])
    second, second_user = member(['chat:use', 'knowledge:read'])
    operator, operator_user = member(['gap:read', 'gap:create', 'gap:update'])
    for client in (first, first, second):
        assert events(ask(client, '清关材料需要哪些'))[-1][1]['evidence_status'] == 'insufficient'
    assert operator.get('/api/knowledge-gaps').json() == {'items': [], 'total': 0}
    # A gap-only operator is assignable using the shared operational-scope interface.
    scoped = admin.put(f"/api/users/{operator_user['id']}/operation-scope", json={
        'revision': 0, 'department_ids': [department['id']]})
    assert scoped.status_code == 200, scoped.text
    listing = operator.get('/api/knowledge-gaps?page_size=1').json()
    assert listing['total'] == 1
    assert len(listing['items']) == 1
    gap = listing['items'][0]
    assert gap['owner_id'] == first_user['id']
    assert gap['frequency'] == 2 and gap['recent_frequency'] == 2
    assert gap['categories'] == []  # gap:read is not content access.
    owner = own_scope(admin)
    admin.put(f'/api/users/{owner}/operation-scope', json={
        'revision': 1, 'user_ids': [first_user['id'], second_user['id']]})
    both = admin.get('/api/knowledge-gaps').json()['items']
    other = next(item for item in both if item['owner_id'] == second_user['id'])
    assert operator.get(f"/api/knowledge-gaps/{other['id']}").status_code == 404
    assert operator.post(f"/api/knowledge-gaps/{other['id']}/tasks", json={
        'assignee_id': operator_user['id']}).status_code == 404
    task = operator.post(f"/api/knowledge-gaps/{gap['id']}/tasks", json={
        'assignee_id': operator_user['id']})
    assert task.status_code == 200, task.text
    reader, reader_user = member(['gap:read'])
    admin.put(f"/api/users/{reader_user['id']}/operation-scope", json={
        'revision': 0, 'user_ids': [first_user['id']]})
    assert reader.get(f"/api/knowledge-gap-tasks/{task.json()['id']}").status_code == 200
    assert reader.post(f"/api/knowledge-gaps/{gap['id']}/tasks", json={
        'assignee_id': reader_user['id']}).status_code == 403
    assert reader.post(f"/api/knowledge-gap-tasks/{task.json()['id']}/verify", headers={
        'Idempotency-Key': 'forbidden'}, json={}).status_code == 403
    # Revoking scope affects list, task and verification immediately.
    admin.put(f"/api/users/{operator_user['id']}/operation-scope", json={'revision': 1})
    assert operator.get('/api/knowledge-gaps').json()['total'] == 0
    assert operator.get(f"/api/knowledge-gap-tasks/{task.json()['id']}").status_code == 404
    assert operator.post(f"/api/knowledge-gap-tasks/{task.json()['id']}/verify", headers={
        'Idempotency-Key': 'scope-revoked'}, json={}).status_code == 404


def test_incomplete_and_sufficient_retrieval_do_not_collect(admin, database):
    # No active snapshot is not a normal complete retrieval.
    assert events(ask(admin, '清关材料需要哪些'))[-1][1]['evidence_status'] == 'insufficient'
    own_scope(admin)
    assert admin.get('/api/knowledge-gaps').json()['total'] == 0
    import_document(admin)
    from test_chat_http import QUESTION
    response = ask(admin, QUESTION)
    assert events(response)[-1][1]['evidence_status'] == 'used'
    assert admin.get('/api/knowledge-gaps').json()['total'] == 0
