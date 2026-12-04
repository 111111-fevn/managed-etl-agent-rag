"""T13 public HTTP boundary with real PostgreSQL/BGE; Chat is protocol-only."""
from uuid import uuid4
import json
from time import perf_counter
from knowledge_platform.db import connect
from test_chat_http import settings, database, clean, admin, member, chat_server, ask, events, network, rows
from test_faq_http import publish


def answer(stream):
    return ''.join(p.get('content', '') for event, p in stream if event == 'delta')


def test_semantic_boundary_without_configured_chat(admin, database, monkeypatch):
    faq, body = publish(admin)
    # No Chat provider is configured in the app used for these direct answers.
    monkeypatch.setattr(admin.app.state.settings, 'chat_base_url', None)
    monkeypatch.setattr(admin.app.state.settings, 'chat_model', None)
    results=[]
    for question, path in [('AX-100多久清洗一次滤网','faq_semantic'),
                           ('AX-100的清洁间隔是多久','faq_semantic'),
                           ('BX-200何时清洁','retrieval'),
                           ('AX-100清洁时要断电吗','retrieval'),
                           ('AX-100不用清洁吗','retrieval'),
                           ('今天的天气如何','retrieval')]:
        started=perf_counter(); stream=events(ask(admin,question)); elapsed=round((perf_counter()-started)*1000)
        results.append({'question':question,'expected_path':path,'elapsed_ms':elapsed,'terminal':stream[-1]})
        assert stream[0][0]=='meta' and stream[0][1]['path']==path,stream
        assert sum(event=='meta' for event,_ in stream)==1
        assert stream[-1][1].get('path','retrieval')==path,stream
        if path=='faq_semantic':
            assert stream[-1][0]=='done',stream
            assert answer(stream)==body['answer']
            assert stream[-1][1]['usage']['embedding']['calls']==1
            assert stream[-1][1]['usage']['chat']['calls']==0
    print('T13 HTTP MEASUREMENTS '+json.dumps(results,ensure_ascii=False))


def test_exact_cache_revalidates_revision_acl_and_switch(admin, member, chat_server):
    faq, body = publish(admin)
    reader, user = member(['faq:read', 'chat:use', 'faq:update'])
    cache_operator, cache_user = member(['faq:read', 'faq:cache'])
    outsider, _ = member(['faq:read', 'chat:use', 'faq:cache'])
    acl = admin.put('/api/faqs/' + faq['id'] + '/acl', json={'revision':faq['revision'], 'user_ids':[user['id'],cache_user['id'],admin.get('/api/auth/me').json()['id']]}).json()
    with connect(admin.app.state.settings) as db:
        db.execute('INSERT INTO faq_managers(faq_id,user_id) VALUES (%s,%s),(%s,%s)',
                   (faq['id'],user['id'],faq['id'],cache_user['id']))
    key, request = str(uuid4()), str(uuid4())
    started=perf_counter()
    cold = events(ask(reader, question='  ＡＸ－１００　何时清洁？！ ', key=key, client_request_id=request))
    cold_ms=round((perf_counter()-started)*1000)
    assert cold[0][0] == 'meta' and cold[0][1]['path'] == 'faq_exact'
    assert sum(event=='meta' for event,_ in cold)==1
    assert cold[-1][0] == 'done', cold
    assert cold[-1][1]['faq_direct_hit'] is True
    assert answer(cold) == body['answer']
    assert cold[-1][1]['path'] == 'faq_exact'
    assert cold[-1][1]['usage']['chat']['calls'] == cold[-1][1]['usage']['embedding']['calls'] == 0
    replay = events(ask(reader, question='  ＡＸ－１００　何时清洁？！ ', key=key, client_request_id=request))
    assert replay[-1][1] == cold[-1][1]
    with connect(admin.app.state.settings) as db:
        assert db.execute('SELECT count(*) AS n FROM chat_terminal_events WHERE request_id=%s',
                          (cold[0][1]['request_id'],)).fetchone()['n']==1
    started=perf_counter(); hot = events(ask(reader)); hot_ms=round((perf_counter()-started)*1000)
    print('T13 EXACT MEASUREMENTS '+json.dumps({'cold_http_ms':cold_ms,'hot_http_ms':hot_ms,
          'cold':cold[-1][1], 'hot':hot[-1][1]},ensure_ascii=False))
    assert hot[-1][1]['cache_hit'] is True
    assert answer(hot) == body['answer']
    denied = events(ask(outsider))
    assert faq['id'] not in str(denied) and body['answer'] not in answer(denied)
    assert denied[-1][1].get('faq_direct_hit') is False
    assert reader.put('/api/faqs/'+faq['id']+'/cache', json={'revision':acl['revision'],'cache_enabled':False}).status_code == 403
    assert outsider.put('/api/faqs/'+faq['id']+'/cache', json={'revision':acl['revision'],'cache_enabled':False}).status_code == 404
    toggled=cache_operator.put('/api/faqs/'+faq['id']+'/cache',json={'revision':acl['revision'],'cache_enabled':False})
    assert toggled.status_code==200,toggled.text
    fallback=events(ask(reader))
    assert fallback[-1][0]=='done' and not fallback[-1][1]['faq_direct_hit'],fallback
    assert fallback[-1][1]['usage']['chat']['calls'] == 1
    assert reader.get('/api/faqs/'+faq['id']).status_code==200
    current=toggled.json()
    revised=admin.put('/api/faqs/'+faq['id'],json={**body,'revision':current['revision'],'answer':'AX-100 应在运行800小时后清洁滤网。'})
    assert revised.status_code==200,revised.text
    current=revised.json()
    assert admin.put('/api/faqs/'+faq['id']+'/cache',json={'revision':current['revision'],'cache_enabled':True}).status_code==200
    assert '800' in answer(events(ask(reader)))
    current=admin.get('/api/faqs/'+faq['id']).json()
    assert admin.put('/api/faqs/'+faq['id']+'/acl',json={'revision':current['revision'],'user_ids':[admin.get('/api/auth/me').json()['id']]}).status_code==200
    revoked=events(ask(reader))
    assert faq['id'] not in str(revoked) and '800' not in answer(revoked)
    current=admin.get('/api/faqs/'+faq['id']).json()
    disabled=admin.put('/api/faqs/'+faq['id']+'/enabled',json={'revision':current['revision'],'enabled':False})
    assert disabled.status_code==200
    assert admin.get('/api/faqs/'+faq['id']).status_code==404
    assert not events(ask(admin))[-1][1]['faq_direct_hit']
    assert admin.put('/api/faqs/'+faq['id']+'/enabled',json={'revision':disabled.json()['revision'],'enabled':True}).status_code==200
    current=admin.get('/api/faqs/'+faq['id']).json()
    assert admin.post('/api/faqs/'+faq['id']+'/withdraw',json={'revision':current['revision']}).status_code==200
    withdrawn=events(ask(admin))
    assert faq['id'] not in str(withdrawn) and '800' not in answer(withdrawn)


def test_faq_stops_between_batches_without_caching_partial_answer(admin, database, network):
    faq, body=publish(admin,answer='AX-100 每运行500小时清洁滤网。'*300)
    key, request=str(uuid4()),str(uuid4())
    received=[]
    with network.stream('POST','/api/chat',headers={'Idempotency-Key':key},
                        json={'question':body['question'],'client_request_id':request}) as stream:
        stopped=False
        for line in stream.iter_lines():
            received.append(line)
            if line.startswith('event: delta') and not stopped:
                response=admin.put('/api/faqs/'+faq['id']+'/enabled',
                                   json={'revision':faq['revision'],'enabled':False})
                assert response.status_code==200,response.text
                stopped=True
    text='\n'.join(received)
    assert 'event: error' in text and 'event: done' not in text
    terminal=rows(database.database_url,'SELECT * FROM chat_terminal_events')
    assert len(terminal)==1 and terminal[0]['final_answer'] is None
    assert rows(database.database_url,'SELECT * FROM faq_answer_cache')==[]
    assert events(ask(admin,key=key,client_request_id=request))[-1][0]=='error'
