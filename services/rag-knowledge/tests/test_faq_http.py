"""FAQ independent ACL/lifecycle and typed history; true PG/BGE, protocol-only Chat."""
from concurrent.futures import ThreadPoolExecutor
import json
from uuid import uuid4
import pytest
from psycopg.types.json import Jsonb
from test_chat_http import (settings, database, clean, admin, member, chat_server,
                            import_document, ask, events, rows)
from knowledge_platform.db import connect
from knowledge_platform.knowledge.index import SourceIndex


def publish(admin, **changes):
    body = {'revision': 0, 'question': 'AX-100 何时清洁', 'answer': 'AX-100 应在运行500小时后清洁滤网。',
            'variants': ['AX-100清洁周期'], 'acl': {'global': True}, **changes}
    response = admin.post('/api/faqs', json=body)
    assert response.status_code == 201, response.text
    return response.json(), body


def test_publication_revision_suggestions_and_withdrawal(admin, settings):
    faq, body = publish(admin)
    assert admin.get('/api/faqs/suggestions?q=AX-100').json()['items'][0]['id'] == faq['id']
    assert admin.put('/api/faqs/' + faq['id'], json=body).status_code == 409
    revised = admin.put('/api/faqs/' + faq['id'], json={**body, 'revision': faq['revision'],
        'answer': 'AX-100 应在运行800小时后清洁滤网。'})
    assert revised.status_code == 200, revised.text
    updated = revised.json()
    assert updated['published_version'] != faq['published_version']
    search = admin.post('/api/faqs/search', json={'question': body['question']})
    assert search.status_code == 200, search.text
    assert search.json()['status'] == 'complete', search.text
    assert {'faq_vector', 'faq_bm25'}.issubset({r['method'] for r in search.json()['routes']})
    assert any(c['kind'] == 'faq' and c['faq_id'] == faq['id'] for c in search.json()['items'])
    assert admin.post('/api/faqs/' + faq['id'] + '/withdraw', json={'revision': updated['revision']}).status_code == 200
    assert admin.get('/api/faqs/' + faq['id']).status_code == 404
    assert admin.get('/api/faqs/suggestions?q=AX-100').json()['items'] == []


def test_independent_acl_source_pruning_and_maintenance(admin, member, database):
    reader, user = member(['faq:read', 'knowledge:read', 'faq:update', 'faq:publish', 'faq:acl', 'faq:delete'])
    document = import_document(admin)
    detail=admin.get('/api/documents/'+document).json()
    faq, body=publish(admin,source_refs=[{'document_id':document,'document_version':detail['published_version']}])
    assert reader.get('/api/faqs/'+faq['id']).json()['source_refs']
    # A readable source and operation capability never grant FAQ maintenance.
    assert reader.put('/api/faqs/'+faq['id'],json={**body,'revision':faq['revision']}).status_code == 404
    response=admin.put('/api/documents/'+document+'/acl',json={'revision':detail['revision'],'global':False})
    assert response.status_code == 200,response.text
    projection=reader.get('/api/faqs/'+faq['id']).json()
    assert projection['answer'] and projection['source_refs'] == []
    assert document not in json.dumps(projection)
    # Sources need not be reread to revise or withdraw the independently managed FAQ.
    revised=admin.put('/api/faqs/'+faq['id'],json={k:v for k,v in {**body,'revision':faq['revision'],'answer':'AX-100 每500小时清洁。'}.items() if k!='source_refs'})
    assert revised.status_code == 200,revised.text
    current=revised.json()
    assert admin.put('/api/faqs/'+faq['id']+'/acl',json={'revision':current['revision'],'user_ids':[admin.get('/api/auth/me').json()['id']]}).status_code == 200
    assert reader.get('/api/faqs/'+faq['id']).status_code == 404
    assert reader.get('/api/faqs/suggestions?q=AX-100').json()['items'] == []
    assert reader.post('/api/faqs/search',json={'question':'AX-100清洁'}).json()['items'] == []


def test_management_scope_is_applied_before_limit(admin, member, database):
    owner = admin.get('/api/auth/me').json()['id']
    _, outsider = member(['faq:read'])
    mine, body = publish(admin)
    assigned, hidden = str(uuid4()), str(uuid4())
    with connect(database) as db:
        for faq_id, creator, visible in [(str(uuid4()), outsider['id'], True) for _ in range(101)] + [
                (assigned, outsider['id'], True), (hidden, owner, False)]:
            version = str(uuid4())
            db.execute('INSERT INTO faqs(id,kb_id,created_by,published_version,reviewed_by,acl_global) '
                       'VALUES (%s,%s,%s,%s,%s,%s)',
                       (faq_id, 'default', creator, version, creator, visible))
            db.execute('INSERT INTO faq_versions(faq_id,version,question,answer,variants,reviewed_by,snapshot_id) '
                       "VALUES (%s,%s,%s,%s,'[]',%s,%s)",
                       (faq_id, version, body['question'], body['answer'], creator, str(uuid4())))
        db.execute('INSERT INTO faq_managers VALUES (%s,%s),(%s,%s)', (assigned, owner, hidden, owner))
    response = admin.get('/api/faqs', params={'view': 'manage', 'q': body['question'], 'limit': 100})
    assert response.status_code == 200, response.text
    assert {item['id'] for item in response.json()['items']} == {mine['id'], assigned}


def test_four_routes_typed_faq_history_does_not_depend_on_sources(admin, member, database, chat_server, monkeypatch):
    document=import_document(admin)
    detail=admin.get('/api/documents/'+document).json()
    faq,body=publish(admin,source_refs=[{'document_id':document,'document_version':detail['published_version']}])
    reader,user=member(['chat:use','faq:read','audit:read'])  # FAQ body is independent of knowledge:read.
    assert admin.put('/api/users/'+user['id']+'/operation-scope',json={'revision':0,'user_ids':[user['id']],'department_ids':[]}).status_code==200
    response=ask(reader)
    stream=events(response)
    assert stream[-1][0]=='done',response.text
    citations=next(payload['items'] for event,payload in stream if event=='citations')
    assert citations and all(c['kind']=='faq' and c['faq_id']==faq['id'] for c in citations)
    meta=stream[0][1]
    used=rows(database.database_url,'SELECT * FROM chat_used_evidence WHERE message_id=%s',(meta['message_id'],))
    assert used and all(r['kind']=='faq' and r['document_id'] is None and r['faq_version']==faq['published_version'] for r in used)
    assert reader.get('/api/citations/'+citations[0]['id']).json()['faq_id']==faq['id']
    audit=reader.get('/api/audits/'+meta['request_id'])
    assert audit.status_code==200,audit.text
    assert audit.json()['allowed_evidence'][0]['kind']=='faq'
    assert audit.json()['allowed_evidence'][0]['faq_id']==faq['id']
    assert document not in audit.text
    assert admin.put('/api/documents/'+document+'/acl',json={'revision':detail['revision'],'global':False}).status_code==200
    history=reader.get('/api/chat/conversations/'+meta['conversation_id']).json()
    assert history['messages'][0]['answer'] != '该回答所依据的资料已不可用'
    # Document republish must retain FAQ snapshot and all four retrieval routes.
    another=import_document(admin,name='another.txt')
    search=admin.post('/api/faqs/search',json={'question':body['question']}).json()
    assert search['status']=='complete',search
    assert {r['method'] for r in search['routes']}=={'vector','bm25','faq_vector','faq_bm25'}
    assert any(c['kind']=='faq' for c in search['items'])
    monkeypatch.setattr(database,'knowledge_deployment_revision',database.knowledge_deployment_revision+'-faq-rebuild')
    import_document(admin,name='scheme-rebuild.txt')
    rebuilt=admin.post('/api/faqs/search',json={'question':body['question']}).json()
    assert rebuilt['status']=='complete',rebuilt
    assert any(c['kind']=='faq' for c in rebuilt['items'])
    assert admin.post('/api/faqs/'+faq['id']+'/withdraw',json={'revision':faq['revision']}).status_code==200
    assert reader.get('/api/citations/'+citations[0]['id']).status_code==404
    assert reader.get('/api/audits/'+meta['request_id']).json()['allowed_evidence']==[]
    history=reader.get('/api/chat/conversations/'+meta['conversation_id']).json()
    assert history['messages'][0]['answer']=='该回答所依据的资料已不可用'


def test_reviewed_candidate_publication_live_scope_and_independent_revision(admin, database, chat_server):
    from test_faq_mining_http import config, launch
    owner=admin.get('/api/auth/me').json()['id']
    grant=admin.put('/api/users/'+owner+'/operation-scope',json={'revision':0,'user_ids':[owner],'department_ids':[]})
    assert grant.status_code==200,grant.text
    document=import_document(admin)
    for question in ('AX-100 何时清洁', 'AX-100 清洁周期'):
        assert events(ask(admin, question=question))[-1][1]['status']=='completed'
    job=launch(admin,database,config(admin,owner,min_frequency=2))
    assert job['status']=='succeeded',job
    candidate=admin.get('/api/faq-mining/candidates').json()['items'][0]
    body={'revision':0,'question':candidate['question'],'answer':'AX-100 每运行500小时清洁滤网。',
          'acl':{'global':True},'candidate_id':candidate['id'],'candidate_revision':candidate['revision']}
    assert admin.post('/api/faqs',json=body).status_code==409
    reviewed=admin.put('/api/faq-mining/candidates/'+candidate['id'],json={
        'revision':candidate['revision'],'question':body['question'],'answer':body['answer']}).json()
    before_threshold=admin.get('/api/faq-mining/candidates/'+candidate['id']).json()
    assert before_threshold['evaluation']['cohesion'] < 1.0
    threshold=before_threshold['evaluation']['cohesion']+0.000001
    config_item=admin.get('/api/faq-mining/configs').json()['items'][0]
    stricter=admin.put('/api/faq-mining/configs/'+config_item['id'],json={
        **{key:config_item[key] for key in ('name','user_ids','department_ids','enabled','interval_minutes',
                                             'window_days','min_frequency')},
        'semantic_threshold':threshold,'revision':config_item['revision']})
    assert stricter.status_code==200,stricter.text
    current=admin.get('/api/faq-mining/candidates/'+candidate['id']).json()
    assert current['evaluation']['current_semantic_threshold']==threshold and not current['eligible']
    assert admin.post('/api/faqs',json={**body,'candidate_revision':reviewed['revision']}).status_code==409
    restored=admin.put('/api/faq-mining/configs/'+config_item['id'],json={
        **{key:config_item[key] for key in ('name','user_ids','department_ids','enabled','interval_minutes',
                                             'window_days','min_frequency')},
        'semantic_threshold':config_item['semantic_threshold'],'revision':stricter.json()['revision']})
    assert restored.status_code==200,restored.text
    response=admin.post('/api/faqs',json={**body,'candidate_revision':reviewed['revision']})
    assert response.status_code==201,response.text
    faq=response.json()
    assert faq['candidate_id']==candidate['id'] and faq['source_refs'][0]['document_id']==document
    assert admin.post('/api/faqs',json={**body,'candidate_revision':reviewed['revision']}).status_code==409
    published=admin.get('/api/faq-mining/candidates/'+candidate['id']).json()
    assert published['status']=='published' and published['revision']==reviewed['revision']+1
    source=admin.get('/api/documents/'+document).json()
    assert admin.put('/api/documents/'+document+'/acl',json={'revision':source['revision'],'global':False}).status_code==200
    revise=admin.put('/api/faqs/'+faq['id'],json={'revision':faq['revision'],'question':body['question'],
        'answer':'AX-100 每500小时清洁滤网。','acl':{'global':True}})
    assert revise.status_code==200,revise.text
    assert revise.json()['source_refs']==[]
    assert admin.post('/api/faqs/'+faq['id']+'/withdraw',json={'revision':revise.json()['revision']}).status_code==200


def test_failed_revision_keeps_old_snapshot_and_concurrent_revision_conflicts(admin, database, monkeypatch):
    faq,body=publish(admin)
    import knowledge_platform.faq.service as service
    real_audit=service.audit
    def fail(*args,**kwargs):
        raise RuntimeError('publication transaction failed')
    monkeypatch.setattr(service,'audit',fail)
    with pytest.raises(RuntimeError,match='publication transaction failed'):
        admin.put('/api/faqs/'+faq['id'],json={**body,'revision':faq['revision'],'answer':'失败修订'})
    monkeypatch.setattr(service,'audit',real_audit)
    assert admin.get('/api/faqs/'+faq['id']).json()['published_version']==faq['published_version']
    search=admin.post('/api/faqs/search',json={'question':body['question']}).json()
    assert search['status']=='complete' and search['items'][0]['published_version']==faq['published_version']
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda _:admin.put('/api/faqs/'+faq['id'],json={**body,'revision':faq['revision']}),range(2)))
    assert sorted(r.status_code for r in results)==[200,409],[r.text for r in results]
