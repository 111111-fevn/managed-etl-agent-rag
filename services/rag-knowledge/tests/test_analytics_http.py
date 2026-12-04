"""T15: a few public HTTP scenarios; labelled fixtures never claim real Chat evidence."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from knowledge_platform.db import connect
from knowledge_platform.analytics.worker import AnalyticsWorker
from psycopg.types.json import Jsonb
from test_faq_http import publish
from test_chat_http import import_document
import json
from test_chat_http import settings, database, clean, admin, member, chat_server, ask, events


def grant(admin, ids):
    owner = admin.get('/api/auth/me').json()['id']
    previous = admin.get(f'/api/users/{owner}/operation-scope').json()
    response = admin.put(f'/api/users/{owner}/operation-scope', json={'revision': previous['revision'], 'user_ids': ids, 'department_ids': []})
    assert response.status_code == 200, response.text


def test_visits_are_idempotent_scoped_and_use_shanghai_monday(admin, member):
    clock = datetime(2026, 11, 15, 16, 1, tzinfo=timezone.utc)  # Monday 00:01 Shanghai
    admin.app.state.analytics_clock = lambda: clock + timedelta(microseconds=1)
    denied, _ = member([])
    assert denied.post('/api/analytics/visits', json={'event_id': str(uuid4())}).status_code == 403
    reader, user = member(['chat:use'])
    reader.app.state.analytics_clock = lambda: clock
    event = str(uuid4())
    assert reader.post('/api/analytics/visits', json={'event_id': event}).status_code == 201
    assert reader.post('/api/analytics/visits', json={'event_id': event}).status_code == 201
    assert reader.post('/api/analytics/visits', json={'event_id': str(uuid4())}).status_code == 201
    assert reader.get('/api/analytics/dashboard').status_code == 403
    assert admin.get('/api/analytics/dashboard?period=week').json()['metrics']['pv'] == 0
    grant(admin, [user['id']])
    data = admin.get('/api/analytics/dashboard?period=week').json()
    assert data['window']['start'] == '2026-11-15T16:00:00+00:00'
    assert data['metrics']['pv'] == 2 and data['metrics']['uv'] == 1
    assert data['timezone'] == 'Asia/Shanghai'
    assert data['metrics']['faq_direct_rate'] is None


def test_fixed_ledger_http_recalculation_provenance_and_replay(admin, database):
    faq, _ = publish(admin)
    original = events(ask(admin))[0][1]['request_id']
    owner = admin.get('/api/auth/me').json()['id']
    grant(admin, [owner])
    clock = datetime(2026, 11, 16, 5, tzinfo=timezone.utc)
    admin.app.state.analytics_clock = lambda: clock
    accepted = clock - timedelta(hours=1)
    with connect(database) as db:
        template = db.execute('SELECT * FROM chat_used_evidence WHERE request_id=%s', (original,)).fetchone()
        db.execute('UPDATE chat_turns SET accepted_at=%s WHERE request_id=%s', (accepted-timedelta(days=2), original))
        for index, state in enumerate(['completed']*4+['failed','cancelled'], 1):
            request_id, message, conversation = (str(uuid4()) for _ in range(3))
            db.execute('INSERT INTO chat_conversations(id,owner_id) VALUES(%s,%s)', (conversation,owner))
            db.execute('INSERT INTO chat_turns(request_id,owner_id,conversation_id,client_request_id,idempotency_key,'
                       'request_fingerprint,message_id,question,state,result_status,evidence_status,identity_snapshot,'
                       'evidence_complete,evidence_count,accepted_at,timing_version,first_content_at,measured_retrieval_ms) '
                       'VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,true,%s,%s,%s,%s,%s)',
                       (request_id,owner,conversation,request_id,request_id,request_id,message,'  已标记 问题  ' if index==2 else '已标记 问题',
                        state,state,'insufficient' if index==4 else 'used',Jsonb({'fixture':'analytics-known-week-v1'}),
                        int(index<=3),accepted,'accept-v2',accepted+timedelta(milliseconds=index*100),index*50))
            if index<=3:
                columns = list(template)
                evidence = {**template,'message_id':message,'request_id':request_id,'conversation_id':conversation}
                from psycopg import sql
                db.execute(sql.SQL('INSERT INTO chat_used_evidence({}) VALUES({})').format(
                    sql.SQL(',').join(map(sql.Identifier,columns)),sql.SQL(',').join(sql.Placeholder() for _ in columns)),
                    [Jsonb(evidence[c]) if isinstance(evidence[c],dict) else evidence[c] for c in columns])
            db.execute('INSERT INTO chat_terminal_events(request_id,outcome,payload,finished_at) VALUES(%s,%s,%s,%s)',
                       (request_id,state,Jsonb({'faq_direct_hit':index<=2}),accepted+timedelta(milliseconds=index*1000)))
            calls = {1:[('chat','not_requested',0,0),('embedding','provider',11,None)],
                     2:[('chat','not_requested',0,0)],
                     3:[('chat','provider',100,20),('embedding','estimated',7,None),('embedding','unknown',None,None)],
                     4:[('chat','not_requested',0,0),('embedding','provider',13,None)],
                     5:[('chat','unknown',None,None)],6:[('chat','estimated',5,2)]}[index]
            for kind,source,inputs,outputs in calls:
                db.execute('INSERT INTO chat_model_calls(id,request_id,kind,status,outcome,input_tokens,output_tokens,usage_source) '
                           'VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',(str(uuid4()),request_id,kind,
                           'not_requested' if source=='not_requested' else 'completed','no_call' if source=='not_requested' else state,
                           inputs,outputs,source))
    worker = AnalyticsWorker(database,clock=lambda:clock)
    assert admin.get('/api/analytics/dashboard').json()['freshness']['pending'] >= 6
    worker.run_once()
    data = admin.get('/api/analytics/details').json()
    assert data['metrics']['accepted'] == 6
    assert (data['metrics']['completed'],data['metrics']['failed'],data['metrics']['cancelled']) == (4,1,1)
    assert data['metrics']['faq_direct_rate'] == .5 and data['metrics']['evidence_coverage_rate'] == .75
    assert data['metrics']['faqs'] == 1
    assert data['questions'][0]['count'] == 4 and len(data['questions']) == 1
    assert data['resources'][0]['count'] == 3 and data['resources'][0]['kind'] == 'faq'
    assert data['usage']['embedding']['provider']['input_tokens'] == 24
    assert data['usage']['embedding']['provider']['output_unknown'] == 2
    assert data['usage']['embedding']['estimated']['input_tokens'] == 7
    assert data['usage']['embedding']['unknown']['input_unknown'] == 1
    assert data['usage']['chat']['provider']['output_tokens'] == 20
    assert data['usage']['chat']['estimated']['input_tokens'] == 5
    assert data['usage']['chat']['unknown']['input_unknown'] == 1
    latency = data['latency']['completed']['total_ms']
    assert (latency['n'],latency['mean'],latency['p50'],latency['p95']) == (4,2500,2000,4000)
    assert latency['bins'] == [0,2,2,0,0]
    assert all(t['fixture']=='analytics-known-week-v1' for t in data['turns'])
    worker.replay()
    worker.run_once()
    assert admin.get('/api/analytics/dashboard').json()['metrics'] == data['metrics']
    admin.app.state.analytics_clock = lambda:clock+timedelta(seconds=61)
    assert admin.get('/api/analytics/dashboard').json()['freshness']['stale'] is False
    worker.replay()
    assert admin.get('/api/analytics/dashboard').json()['freshness']['stale'] is True
    worker.clock = lambda:clock+timedelta(seconds=61)
    worker.run_once()
    assert admin.get('/api/analytics/dashboard').json()['freshness']['stale'] is False
    revoked = admin.post('/api/faqs/'+faq['id']+'/withdraw',json={'revision':faq['revision']})
    assert revoked.status_code == 200,revoked.text
    hidden = admin.get('/api/analytics/details').json()
    assert hidden['questions'][0]['count'] == 1 and hidden['resources'] == []
    assert faq['id'] not in json.dumps(hidden)


def test_real_bge_http_timing_call_attempts_resource_dedupe_and_hidden_history(admin, member, database):
    document = import_document(admin)
    faq, _ = publish(admin,question='报销截止日期是什么',answer='报销必须在十二月一日之前完成。',variants=[])
    reader, user = member(['chat:use','knowledge:read','faq:read'])
    operator, operator_user = member(['analytics:read','knowledge:read','faq:read'])
    assert admin.put('/api/users/'+operator_user['id']+'/operation-scope',json={
        'revision':0,'user_ids':[user['id']],'department_ids':[]}).status_code == 200
    key, client_id = str(uuid4()), str(uuid4())
    stream = events(ask(reader,key=key,client_request_id=client_id))
    assert stream[-1][0] == 'done', stream
    meta = stream[0][1]
    assert events(ask(reader,key=key,client_request_id=client_id))[-1][0]=='done'
    direct = events(ask(reader,question='报销截止日期是什么'))
    assert direct[-1][1]['faq_direct_hit'] is True
    # The insufficient follow-up retains undisplayed document history as an actual dependency.
    follow = events(ask(reader,question='AX-100 运行多久要清洁滤网',conversation_id=meta['conversation_id']))
    assert follow[-1][0]=='done',follow
    worker = AnalyticsWorker(database)
    worker.run_once()
    data = operator.get('/api/analytics/details').json()
    assert data['metrics']['accepted']==3 and data['metrics']['completed']==3
    assert data['metrics']['documents']==1 and data['metrics']['faqs']==1
    real = next(t for t in data['turns'] if t['request_id']==meta['request_id'])
    assert real['latency']['version']=='accept-v2'
    assert 0 < real['latency']['first_output_ms'] <= real['latency']['total_ms']
    assert 0 < real['latency']['retrieval_ms'] <= real['latency']['first_output_ms']
    assert sum(c['kind']=='embedding' and c['status']=='completed' for c in real['calls'])==2
    assert next(r for r in data['resources'] if r['resource_id']==document)['count']==1
    history = next(t for t in data['turns'] if t['request_id']==follow[0][1]['request_id'])
    assert history['evidence'] and not any(e['displayed'] for e in history['evidence'])
    document_view = admin.get('/api/documents/'+document).json()
    assert admin.put('/api/documents/'+document+'/acl',json={'revision':document_view['revision'],
        'global':False,'user_ids':[user['id']]}).status_code==200
    hidden = operator.get('/api/analytics/details').json()
    assert document not in json.dumps(hidden)
    assert [r['resource_id'] for r in hidden['resources']]==[faq['id']]
    assert len(hidden['turns'])==1
    grant_body={'revision':1,'user_ids':[],'department_ids':[]}
    assert admin.put('/api/users/'+operator_user['id']+'/operation-scope',json=grant_body).status_code==200
    empty = operator.get('/api/analytics/details').json()
    assert empty['metrics']['accepted']==0 and empty['turns']==[] and empty['questions']==[]
