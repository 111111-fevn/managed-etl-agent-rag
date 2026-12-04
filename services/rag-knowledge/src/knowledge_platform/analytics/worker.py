"""Replayable whole-turn projection; queue and facts commit together (never += counts)."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import unicodedata

from psycopg.types.json import Jsonb
from ..db import connect

PROJECTION_VERSION = 'analytics-turn-v1'
CLUSTER_VERSION = 'question-nfkc-casefold-space-v1'


class AnalyticsWorker:
    def __init__(self, settings, *, clock=None):
        self.settings = settings
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def replay(self):
        with connect(self.settings) as db:
            db.execute('INSERT INTO analytics_pending(request_id) SELECT request_id FROM chat_turns '
                       'ON CONFLICT(request_id) DO UPDATE SET changed_at=clock_timestamp()')

    def run_once(self):
        try:
            with connect(self.settings) as db:
                queued = db.execute('SELECT request_id FROM analytics_pending ORDER BY changed_at,request_id '
                                    'LIMIT %s FOR UPDATE SKIP LOCKED', (self.settings.analytics_batch_size,)).fetchall()
                now = self.clock()
                request_ids = [item['request_id'] for item in queued]
                if request_ids:
                    turns_by_id = {
                        row['request_id']: row
                        for row in db.execute(
                            'SELECT t.*,e.payload AS terminal_payload,e.finished_at FROM chat_turns t '
                            'LEFT JOIN chat_terminal_events e USING(request_id) WHERE t.request_id=ANY(%s::text[])',
                            (request_ids,),
                        ).fetchall()
                    }
                    evidence_by_id: dict[str, list[dict]] = {rid: [] for rid in request_ids}
                    for item in db.execute(
                        'SELECT * FROM chat_used_evidence WHERE request_id=ANY(%s::text[]) ORDER BY request_id,identity_key',
                        (request_ids,),
                    ).fetchall():
                        evidence_by_id[item['request_id']].append(item)
                    calls_by_id: dict[str, list[dict]] = {rid: [] for rid in request_ids}
                    call_cols = ('id', 'kind', 'status', 'outcome', 'input_tokens', 'output_tokens', 'total_tokens', 'usage_source')
                    for call in db.execute(
                        'SELECT request_id,id,kind,status,outcome,input_tokens,output_tokens,total_tokens,usage_source '
                        'FROM chat_model_calls WHERE request_id=ANY(%s::text[]) ORDER BY request_id,created_at,id',
                        (request_ids,),
                    ).fetchall():
                        calls_by_id[call['request_id']].append({col: call[col] for col in call_cols})
                    upserts = []
                    for request_id in request_ids:
                        row = turns_by_id.get(request_id)
                        if row is None:
                            continue
                        normalized = ' '.join(unicodedata.normalize('NFKC', row['question']).casefold().split())
                        total = ((row['finished_at'] - row['accepted_at']).total_seconds() * 1000
                                 if row['timing_version'] and row['finished_at'] else None)
                        first = ((row['first_content_at'] - row['accepted_at']).total_seconds() * 1000
                                 if row['timing_version'] and row['first_content_at'] else None)
                        fact = {'state': row['state'], 'result_status': row['result_status'],
                                'evidence_status': row['evidence_status'], 'failure_code': row['failure_code'],
                                'question': row['question'], 'evidence_complete': row['evidence_complete'],
                                'evidence_count': row['evidence_count'], 'evidence': evidence_by_id[request_id],
                                'calls': calls_by_id[request_id],
                                'faq_direct_hit': bool((row['terminal_payload'] or {}).get('faq_direct_hit')),
                                'cluster_version': CLUSTER_VERSION,
                                'cluster_id': sha256(normalized.encode()).hexdigest(),
                                'fixture': row['identity_snapshot'].get('fixture'),
                                'latency': {'version': row['timing_version'] or 'legacy-stream-v1',
                                            'first_output_ms': first, 'total_ms': total,
                                            'retrieval_ms': row['measured_retrieval_ms'] if row['timing_version'] else None}}
                        fact = json.loads(json.dumps(fact, default=str))
                        upserts.append((request_id, row['owner_id'], row['accepted_at'], Jsonb(fact), now, PROJECTION_VERSION))
                    if upserts:
                        with db.cursor() as cursor:
                            cursor.executemany(
                                'INSERT INTO analytics_turns(request_id,owner_id,accepted_at,fact,projected_at,projection_version) '
                                'VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(request_id) DO UPDATE SET '
                                'fact=EXCLUDED.fact,projected_at=EXCLUDED.projected_at,projection_version=EXCLUDED.projection_version',
                                upserts,
                            )
                    db.execute('DELETE FROM analytics_pending WHERE request_id=ANY(%s::text[])', (request_ids,))
                db.execute('UPDATE analytics_worker_state SET last_success_at=%s,last_error=NULL WHERE id', (now,))
                return len(queued)
        except Exception:
            # Do not persist raw exception text: SQL/model errors may contain sensitive content.
            with connect(self.settings) as db:
                db.execute("UPDATE analytics_worker_state SET last_error='projection_failed' WHERE id")
            raise
