"""Operations aggregates with explicit denominators and call-level usage provenance."""
from collections import Counter, defaultdict
from datetime import timedelta, timezone
from math import ceil
from zoneinfo import ZoneInfo

from .access import scope, readable_facts
from .worker import CLUSTER_VERSION, PROJECTION_VERSION
from ..chat.identity import from_row
from ..knowledge.access import read_predicate
from ..faq.access import read_predicate as faq_predicate

SHANGHAI = ZoneInfo('Asia/Shanghai')


def window(now, period):
    local = now.astimezone(SHANGHAI)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == 'week':
        start -= timedelta(days=start.weekday())
    elif period == 'month':
        start = start.replace(day=1)
    return start.astimezone(timezone.utc), now.astimezone(timezone.utc)


def usage(calls):
    result = {kind: {source: {'calls': 0, 'input_tokens': 0, 'output_tokens': 0,
                             'input_unknown': 0, 'output_unknown': 0}
                     for source in ('provider', 'estimated', 'unknown', 'not_requested')}
              for kind in ('chat', 'embedding')}
    for call in calls:
        source = (call['usage_source'] or 'unknown') if call['status'] != 'planned' else 'unknown'
        bucket = result[call['kind']][source]
        bucket['calls'] += 1
        for name in ('input', 'output'):
            value = call[f'{name}_tokens']
            if value is None:
                bucket[f'{name}_unknown'] += 1
            else:
                bucket[f'{name}_tokens'] += value
    return result


def distribution(values, missing):
    values = sorted(values)
    bins = [0] * 5
    for value in values:
        bins[next((i for i, limit in enumerate((1000, 3000, 10000, 30000)) if value < limit), 4)] += 1
    return {'n': len(values), 'missing': missing,
            'mean': sum(values)/len(values) if values else None,
            'p50': values[ceil(len(values)*.5)-1] if values else None,
            'p95': values[ceil(len(values)*.95)-1] if values else None,
            'bins': bins, 'bin_labels': ['<1s', '1–3s', '3–10s', '10–30s', '≥30s']}


def dashboard(db, actor, now, period, *, details=False, owner_id=None):
    start, end = window(now, period)
    clause, args = scope(db, actor)
    if owner_id:
        clause += ' AND t.owner_id=%s'
        args.append(owner_id)
    rows = db.execute('SELECT t.* FROM analytics_turns t JOIN users u ON u.id=t.owner_id '
                      f'WHERE {clause} AND t.accepted_at >= %s AND t.accepted_at < %s ORDER BY t.accepted_at,t.request_id',
                      (*args, start, end)).fetchall()
    visits = db.execute('SELECT t.event_id,t.owner_id,t.occurred_at,t.fixture FROM analytics_visits t '
                        f'JOIN users u ON u.id=t.owner_id WHERE {clause} AND u.enabled AND '
                        't.occurred_at >= %s AND t.occurred_at < %s ORDER BY t.occurred_at,t.event_id',
                        (*args, start, end)).fetchall()
    states = Counter(row['fact']['state'] for row in rows)
    completed = [row for row in rows if row['fact']['state'] == 'completed']
    direct = sum(row['fact']['faq_direct_hit'] and
                 not any(c['kind'] == 'chat' and c['status'] != 'not_requested' for c in row['fact']['calls'])
                 for row in completed)
    sufficient = sum(row['fact']['faq_direct_hit'] or row['fact']['evidence_status'] == 'used' for row in completed)
    predicate, params = read_predicate(actor)
    documents = db.execute(f'SELECT count(*) AS n FROM knowledge_documents d WHERE {predicate}', params).fetchone()['n']
    predicate, params = faq_predicate(actor)
    faqs = db.execute(f'SELECT count(*) AS n FROM faqs f WHERE {predicate}', params).fetchone()['n']
    clusters, resources, visible = {}, {}, []
    titles_by_request = readable_facts(db, actor, rows)
    for row in rows:
        fact = row['fact']
        titles = titles_by_request.get(row['request_id'])
        if titles is None:
            continue
        visible.append({'request_id': row['request_id'], 'accepted_at': row['accepted_at'], **fact})
        if fact['state'] != 'completed':
            continue
        group = clusters.setdefault(fact['cluster_id'], {'id': fact['cluster_id'], 'version': fact['cluster_version'],
                                                        'question': fact['question'], 'count': 0})
        group['count'] += 1
        seen = set()
        for item in fact['evidence']:
            if not item['displayed']:
                continue
            resource_id = item['faq_id'] if item['kind'] == 'faq' else item['document_id']
            identity = (item['kind'], item['knowledge_base_id'], resource_id)
            if identity in seen:
                continue
            seen.add(identity)
            resource = resources.setdefault(identity, {'kind': identity[0], 'knowledge_base_id': identity[1],
                                                       'resource_id': identity[2], 'title': titles[from_row(item).key], 'count': 0})
            resource['count'] += 1
    latency = {}
    for state in ('completed', 'failed', 'cancelled'):
        population = [r['fact']['latency'] for r in rows if r['fact']['state'] == state]
        latency[state] = {}
        for metric in ('first_output_ms', 'retrieval_ms', 'total_ms'):
            values = [p[metric] for p in population if p[metric] is not None]
            latency[state][metric] = distribution(values, len(population)-len(values))
    trend = defaultdict(lambda: {'pv': 0, 'uv': set(), 'accepted': 0, 'completed': 0, 'failed': 0, 'cancelled': 0})
    for visit in visits:
        day = visit['occurred_at'].astimezone(SHANGHAI).date().isoformat()
        trend[day]['pv'] += 1
        trend[day]['uv'].add(visit['owner_id'])
    for row in rows:
        day = row['accepted_at'].astimezone(SHANGHAI).date().isoformat()
        trend[day]['accepted'] += 1
        if row['fact']['state'] in ('completed','failed','cancelled'):
            trend[day][row['fact']['state']] += 1
    pending = db.execute('SELECT count(*) AS n,min(p.changed_at) AS oldest FROM analytics_pending p '
                         f'JOIN chat_turns t USING(request_id) JOIN users u ON u.id=t.owner_id WHERE {clause}', args).fetchone()
    worker = db.execute('SELECT * FROM analytics_worker_state WHERE id').fetchone()
    last = worker['last_success_at']
    lag = max(0, (now-pending['oldest']).total_seconds()) if pending['oldest'] else 0
    stale = bool(worker['last_error'] or (pending['n'] and (not last or (now-last).total_seconds()>60 or lag>60)))
    result = {'timezone': 'Asia/Shanghai', 'week_start': 'Monday',
              'window': {'start': start, 'end': end, 'period': period},
              'metrics': {'pv': len(visits), 'uv': len({v['owner_id'] for v in visits}), 'accepted': len(rows),
                          'completed': states['completed'], 'failed': states['failed'], 'cancelled': states['cancelled'],
                          'in_progress': states['accepted']+states['running'], 'documents': documents, 'faqs': faqs,
                          'faq_direct': direct, 'faq_direct_rate': direct/len(completed) if completed else None,
                          'sufficient': sufficient, 'evidence_coverage_rate': sufficient/len(completed) if completed else None},
              'usage': usage([call for row in rows for call in row['fact']['calls']]), 'latency': latency,
              'questions': sorted(clusters.values(), key=lambda r: (-r['count'], r['id']))[:20],
              'resources': sorted(resources.values(), key=lambda r: (-r['count'], r['kind'], r['resource_id']))[:20],
              'trend': [{'day': day, **{**value, 'uv': len(value['uv'])}} for day,value in sorted(trend.items())],
              'freshness': {'updated_at': last, 'pending': pending['n'], 'lag_seconds': lag, 'stale': stale,
                            'error': worker['last_error'], 'target_seconds': 60, 'projection_version': PROJECTION_VERSION},
              'cluster_version': CLUSTER_VERSION,
              'definitions': {'counts': '当前运营范围内元数据；问题与引用另须全部实际依赖当前可读。无跨范围汇总授权。',
                              'faq_direct_rate': '未调用聊天模型的完整FAQ直答 / 成功完成（含资料不足）',
                              'evidence_coverage_rate': '充分授权证据或FAQ直答 / 成功完成（含资料不足）；排除故障和取消',
                              'latency': 'accept-v2：接受请求至首个原始非空内容、实际检索调用累计、接受至持久化终态时间；旧计时不混算。分位数nearest-rank。',
                              'usage': '逐次调用按来源拆分；unknown显示缺失次数，token总和仅已知部分；not_requested才证明零调用。',
                              'questions': 'NFKC+casefold+空白归一的版本化同文簇，不代表语义聚类或答案正确率。'}}
    if details:
        # Never return a pruned audit row containing an unauthorized original question.
        result['turns'] = visible
        result['visits'] = visits
    return result
