"""One durable scheduler/worker. Claims commit before remote embedding work.

Expired leases become diagnostic failures, never false success. A retry is an explicit
operator action; candidate/member replacement and the terminal job commit atomically.
"""
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from heapq import heappop, heappush
import math
from uuid import uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from ..auth import load_identity
from ..db import connect
from ..models import ModelError, ModelRuntime, embedding_profile_fingerprint
from .service import EVALUATION_VERSION, enqueue, operation_scope, scoped_turns, validate_partition


def cosine(left, right):
    denominator = math.sqrt(math.sumprod(left, left) * math.sumprod(right, right))
    return math.sumprod(left, right) / denominator if denominator else 0.0


def _pairwise_cosines(vectors):
    norms = [math.sqrt(math.sumprod(vec, vec)) for vec in vectors]
    n = len(vectors)
    similarities = {}
    for left in range(n):
        left_vec, left_norm = vectors[left], norms[left]
        for right in range(left + 1, n):
            denom = left_norm * norms[right]
            similarities[(left, right)] = math.sumprod(left_vec, vectors[right]) / denom if denom else 0.0
    return similarities


def complete_link_clusters(questions, similarities, threshold):
    """Merge the strongest complete-link pair, breaking ties by question text.

    similarities contains every (left, right) cosine with left < right. Return
    input indices; neither chronology nor labels decide membership. Cached minima
    and a lazy heap avoid recomputing all cross-member pairs after each merge.
    """
    groups = {i: [i] for i in range(len(questions))}
    signatures = {i: (question,) for i, question in enumerate(questions)}
    scores = dict(similarities)
    heap = []

    def pair(left, right):
        return min(left, right), max(left, right)

    def push(left, right, score):
        if score < threshold:
            return
        signature = tuple(sorted(signatures[left] + signatures[right]))
        heappush(heap, (-score, signature, left, right))

    for (left, right), score in scores.items():
        push(left, right, score)
    next_id = len(questions)
    while heap:
        negative_score, _, left, right = heappop(heap)
        if left not in groups or right not in groups:
            continue
        if -negative_score < threshold:
            break
        merged = sorted(groups.pop(left) + groups.pop(right), key=lambda i: questions[i])
        signatures[next_id] = tuple(questions[i] for i in merged)
        scores.pop(pair(left, right))
        for other in groups:
            score = min(scores.pop(pair(left, other)), scores.pop(pair(right, other)))
            scores[pair(next_id, other)] = score
            push(next_id, other, score)
        groups[next_id] = merged
        next_id += 1
    return sorted(groups.values(), key=lambda group: tuple(questions[i] for i in group))


class MiningWorker:
    def __init__(self, settings, *, clock=None, runtime_factory=ModelRuntime):
        self.settings = settings
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.runtime_factory = runtime_factory

    def schedule_due(self):
        now = self.clock()
        count = 0
        with connect(self.settings) as db:
            db.execute('SELECT pg_advisory_xact_lock(721391048)')
            configs = db.execute('SELECT * FROM faq_mining_configs WHERE enabled AND next_run_at<=%s '
                                 'ORDER BY next_run_at,id FOR UPDATE SKIP LOCKED', (now,)).fetchall()
            for config in configs:
                # Even revoked/changed scopes leave a queryable scheduled execution.
                # The worker authorizes before loading samples or calling embedding.
                enqueue(db, config, f"scheduled:{config['id']}:{config['revision']}:{config['next_run_at'].isoformat()}",
                        'scheduled', now)
                count += 1
                db.execute('UPDATE faq_mining_configs SET next_run_at=%s WHERE id=%s',
                           (now + timedelta(minutes=config['interval_minutes']),config['id']))
        return count

    def run_once(self, *, job_id=None):
        now = self.clock()
        token = str(uuid4())
        with connect(self.settings) as db:
            db.execute("UPDATE faq_mining_jobs SET status='failed',error_code='worker_interrupted',finished_at=%s "
                       "WHERE status='running' AND lease_expires_at<=%s", (now,now))
            row = db.execute("SELECT * FROM faq_mining_jobs WHERE status='queued' " +
                             ('AND id=%s ' if job_id else '') + 'ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1',
                             (job_id,) if job_id else ()).fetchone()
            if not row:
                return False
            db.execute("UPDATE faq_mining_jobs SET status='running',attempt=attempt+1,lease_token=%s,"
                       'lease_expires_at=%s,error_code=NULL WHERE id=%s', (token,now+timedelta(minutes=10),row['id']))
        try:
            self._process(row, token)
        except Exception as exc:
            # Stable codes only; exception/provider text can contain questions or credentials.
            code = exc.code if isinstance(exc, ModelError) else ('scope_changed' if isinstance(exc, HTTPException) else 'mining_failed')
            with connect(self.settings) as db:
                db.execute("UPDATE faq_mining_jobs SET status='failed',error_code=%s,finished_at=%s "
                           "WHERE id=%s AND lease_token=%s AND status='running'", (code,self.clock(),row['id'],token))
        return True

    def _process(self, job, token):
        config = job['config_snapshot']
        with connect(self.settings) as db:
            db.execute('SELECT pg_advisory_xact_lock(721391048)')
            actor = load_identity(db, job['owner_id'])
            if not actor or 'faq:mine' not in actor.permissions:
                raise HTTPException(403, 'scope changed')
            validate_partition(db, actor, config['user_ids'], config['department_ids'])
            current = db.execute('SELECT revision FROM faq_mining_configs WHERE id=%s',(job['config_id'],)).fetchone()
            if current['revision'] != config['revision']:
                raise HTTPException(409, 'config changed')
            scope = operation_scope(db, actor.id)
            turns = scoped_turns(db, actor.id, config,job['window_start'],job['window_end'])
            db.execute('UPDATE faq_mining_jobs SET scope_snapshot=%s WHERE id=%s AND lease_token=%s',
                       (Jsonb(scope),job['id'],token))
        questions = list(dict.fromkeys(turn['question'] for turn in turns))
        vectors, receipts = [], []
        evaluation = {'method': EVALUATION_VERSION, 'model': None, 'model_version': None,
                      'threshold': config['semantic_threshold'], 'interpretation': '余弦相似度阈值，不代表答案正确概率'}
        if questions:
            with connect(self.settings) as db:
                runtime = self.runtime_factory(db, self.settings)
                profile = runtime.profile('embedding')
                evaluation.update(model=profile['model'], model_version=embedding_profile_fingerprint(profile))
                # Keep aggregate multilingual prompt tokens below the deployment's 512-token request cap.
                for start in range(0,len(questions),8):
                    result = runtime.embed(questions[start:start+8], remaining=60)
                    vectors.extend(result.vectors)
                    receipts.append(asdict(result.receipt))
        similarities = _pairwise_cosines(vectors)
        clusters = complete_link_clusters(questions, similarities, config['semantic_threshold'])
        with connect(self.settings) as db:
            db.execute('SELECT pg_advisory_xact_lock(721391048)')
            locked = db.execute('SELECT * FROM faq_mining_jobs WHERE id=%s FOR UPDATE', (job['id'],)).fetchone()
            if locked['status'] != 'running' or locked['lease_token'] != token or locked['lease_expires_at'] <= self.clock():
                raise HTTPException(409, 'lease expired')
            actor = load_identity(db,job['owner_id'])
            if not actor or 'faq:mine' not in actor.permissions or operation_scope(db,actor.id) != scope:
                raise HTTPException(409, 'scope changed')
            current = db.execute('SELECT revision FROM faq_mining_configs WHERE id=%s',(job['config_id'],)).fetchone()
            live = scoped_turns(db,actor.id,config,job['window_start'],job['window_end'],scope=scope)
            if current['revision'] != config['revision'] or {t['request_id'] for t in live} != {t['request_id'] for t in turns}:
                raise HTTPException(409, 'scope changed')
            used = set()
            for group in clusters:
                texts = {questions[j] for j in group}
                members = sorted(t['request_id'] for t in turns if t['question'] in texts)
                if len(members) < config['min_frequency']:
                    continue
                pair_scores = [[questions[left],questions[right],similarities[tuple(sorted((left,right)))]]
                               for pos,left in enumerate(group) for right in group[pos+1:]]
                cluster_eval = Jsonb({**evaluation, 'pair_scores': pair_scores})
                existing = db.execute('SELECT c.* FROM faq_candidates c WHERE c.config_id=%s AND '
                                      '(c.cluster_key=%s OR EXISTS(SELECT 1 FROM faq_candidate_members m '
                                      'WHERE m.candidate_id=c.id AND m.request_id=ANY(%s))) '
                                      'ORDER BY c.created_at,c.id FOR UPDATE OF c',
                                      (job['config_id'],sha256(questions[group[0]].encode()).hexdigest(),members)).fetchall()
                existing = next((item for item in existing if item['id'] not in used),None)
                if existing:
                    candidate_id = existing['id']
                    old = sorted(r['request_id'] for r in db.execute(
                        'SELECT request_id FROM faq_candidate_members WHERE candidate_id=%s',(candidate_id,)).fetchall())
                    db.execute('UPDATE faq_candidates SET last_job_id=%s,window_start=%s,window_end=%s,evaluation=%s,'
                               'revision=revision+%s,updated_at=now() WHERE id=%s',
                               (job['id'],job['window_start'],job['window_end'],cluster_eval,int(old!=members),candidate_id))
                    db.execute('DELETE FROM faq_candidate_members WHERE candidate_id=%s',(candidate_id,))
                else:
                    candidate_id = str(uuid4())
                    cluster_key = sha256(questions[group[0]].encode()).hexdigest()
                    # A changed threshold may split a former cluster. Its old key can
                    # already belong to a reused sibling; overlap remains the stable link.
                    if db.execute('SELECT 1 FROM faq_candidates WHERE config_id=%s AND cluster_key=%s',
                                  (job['config_id'],cluster_key)).fetchone():
                        cluster_key = sha256((cluster_key + job['id']).encode()).hexdigest()
                    db.execute('INSERT INTO faq_candidates(id,config_id,owner_id,cluster_key,question,evaluation,'
                               'window_start,window_end,last_job_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                               (candidate_id,job['config_id'],actor.id,cluster_key,
                                questions[group[0]],cluster_eval,job['window_start'],job['window_end'],job['id']))
                used.add(candidate_id)
                db.execute(
                    'INSERT INTO faq_candidate_members(candidate_id,request_id) SELECT %s,unnest(%s::text[])',
                    (candidate_id, members),
                )
            # Recomputed clusters replace the configuration's active membership map.
            # Merged/expired clusters retain review history but cannot duplicate counts.
            db.execute('DELETE FROM faq_candidate_members m USING faq_candidates c '
                       'WHERE m.candidate_id=c.id AND c.config_id=%s AND NOT(c.id=ANY(%s::text[]))',
                       (job['config_id'],list(used)))
            db.execute("UPDATE faq_mining_jobs SET status='succeeded',evaluation=%s,finished_at=%s,lease_token=NULL,"
                       'lease_expires_at=NULL WHERE id=%s',
                       (Jsonb({**evaluation,'receipts':receipts}),self.clock(),job['id']))
