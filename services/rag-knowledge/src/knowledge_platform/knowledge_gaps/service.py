"""Gap ownership is the boundary for both aggregation and task state.

A normalized question can recur for one owner without creating another gap. Keeping
owners separate prevents a scope grant for one user from changing another user's task.
Source identities remain internal; projections check the reader's current content ACL.
"""
from __future__ import annotations

import re
import unicodedata
from uuid import uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from ..audit import _load_scope, _scope_clause
from ..knowledge.access import can_read_current, read_predicate

SCORE_EXPLANATION = '原始向量相似度；仅表示检索语义接近程度，不是答案正确概率。'


def collect_turn(db, request_id: str) -> None:
    """Called inside the winning chat-terminal transaction, never on replay."""
    row = db.execute('SELECT * FROM chat_turns WHERE request_id=%s', (request_id,)).fetchone()
    evaluation = row['evaluation'] or {}
    retrieval = row['retrieval'] or {}
    if (row['state'] != 'completed' or row['result_status'] != 'completed'
            or row['evidence_status'] != 'insufficient' or retrieval.get('status') != 'complete'
            or evaluation.get('sufficient') is not False or not evaluation.get('evaluation_version')
            or not evaluation.get('policy') or evaluation.get('retrieved', {}).get('sufficient') is not False):
        return
    normalized = re.sub(r'\W+', '', unicodedata.normalize('NFKC', row['question']).casefold())
    gap = db.execute(
        'INSERT INTO knowledge_gaps(id,owner_id,question,normalized_question,evaluation) '
        'VALUES (%s,%s,%s,%s,%s) ON CONFLICT(owner_id,normalized_question) DO UPDATE '
        'SET evaluation=EXCLUDED.evaluation,revision=knowledge_gaps.revision+1,updated_at=now(),'
        "status=CASE WHEN knowledge_gaps.status='resolved' THEN 'reopened' ELSE knowledge_gaps.status END "
        'RETURNING *', (str(uuid4()), row['owner_id'], row['question'], normalized, Jsonb(evaluation)),
    ).fetchone()
    db.execute('INSERT INTO knowledge_gap_occurrences(request_id,gap_id,evaluation) VALUES (%s,%s,%s) '
               'ON CONFLICT(request_id) DO NOTHING', (request_id, gap['id'], Jsonb(evaluation)))


def scoped_gap(db, actor, gap_id, *, lock=False):
    clause, args = _scope_clause(*_load_scope(db, actor.id))
    row = db.execute('SELECT t.*,u.display_name AS owner_name,u.department_id FROM knowledge_gaps t '
                     f'JOIN users u ON u.id=t.owner_id WHERE t.id=%s AND {clause}'
                     + (' FOR UPDATE OF t' if lock else ''), (gap_id, *args)).fetchone()
    if row is None:
        raise HTTPException(404, '知识缺口不存在')
    return row


def scoped_task(db, actor, task_id, *, lock=False):
    # The gap is always locked before its task, including verification and task creation.
    row = db.execute('SELECT gap_id FROM knowledge_gap_tasks WHERE id=%s', (task_id,)).fetchone()
    if row is None:
        raise HTTPException(404, '补文任务不存在')
    gap = scoped_gap(db, actor, row['gap_id'], lock=lock)
    task = db.execute('SELECT * FROM knowledge_gap_tasks WHERE id=%s' + (' FOR UPDATE' if lock else ''),
                      (task_id,)).fetchone()
    return gap, task


def solution_view(db, actor, document_id, version):
    if not document_id or not can_read_current(db, actor, document_id, expected_version=version):
        return None
    row = db.execute('SELECT title FROM knowledge_document_versions WHERE document_id=%s AND version=%s',
                     (document_id, version)).fetchone()
    return {'kind': 'document', 'document_id': document_id, 'document_version': version,
            'title': row['title'], 'url': f'/api/documents/{document_id}'}


def evaluation_view(evaluation):
    """Report reproducible rule inputs without stale source identities or snippets."""
    observations = evaluation.get('observations') or {}
    return {'evaluation_version': evaluation.get('evaluation_version'),
            'policy': evaluation.get('policy'), 'sufficient': evaluation.get('sufficient'),
            'reasons': evaluation.get('reasons', []),
            'observations': {key: observations.get(key) for key in (
                'authorized_evidence_count', 'question_term_count', 'best_question_coverage',
                'semantic_support', 'lexical_support')}}


def gap_view(row):
    evaluation = evaluation_view(row['evaluation'])
    return {key: row[key] for key in ('id', 'owner_id', 'owner_name', 'department_id', 'question',
                                     'status', 'revision', 'created_at', 'updated_at')} | {
        'evaluation': evaluation, 'evaluation_version': evaluation['evaluation_version'],
        'confidence': evaluation['observations']['semantic_support'],
        'score_type': 'vector_raw_similarity', 'score_explanation': SCORE_EXPLANATION,
        'aggregation': 'question_owner', 'recent_days': 30,
    }


def readable_categories_map(db, actor, gap_ids):
    if not gap_ids:
        return {}
    rows = db.execute(
        'SELECT DISTINCT ON (o.gap_id) o.gap_id,t.retrieval FROM knowledge_gap_occurrences o '
        'JOIN chat_turns t ON t.request_id=o.request_id WHERE o.gap_id=ANY(%s::text[]) '
        'ORDER BY o.gap_id,o.created_at DESC,o.request_id DESC',
        (list(gap_ids),),
    ).fetchall()
    candidates_by_gap: dict[str, list[tuple[str, str]]] = {gid: [] for gid in gap_ids}
    doc_ids: set[str] = set()
    for row in rows:
        for candidate in (row['retrieval'] or {}).get('candidates', []):
            if candidate.get('kind', 'document') != 'document':
                continue
            doc_id, version = candidate.get('document_id'), candidate.get('document_version')
            if doc_id and version:
                candidates_by_gap[row['gap_id']].append((doc_id, version))
                doc_ids.add(doc_id)
    cat_by_doc_ver: dict[tuple[str, str], str] = {}
    if doc_ids:
        doc_sql, doc_args = read_predicate(actor)
        for item in db.execute(
            'SELECT d.id,d.published_version,v.category FROM knowledge_documents d '
            'JOIN knowledge_document_versions v ON v.document_id=d.id AND v.version=d.published_version '
            f'WHERE d.id=ANY(%s::text[]) AND {doc_sql}',
            [list(doc_ids), *doc_args],
        ).fetchall():
            if item['category']:
                cat_by_doc_ver[(item['id'], item['published_version'])] = item['category']
    return {
        gid: sorted({cat_by_doc_ver[pair] for pair in pairs if pair in cat_by_doc_ver})
        for gid, pairs in candidates_by_gap.items()
    }


def readable_categories(db, actor, gap_id):
    return readable_categories_map(db, actor, [gap_id]).get(gap_id, [])


def task_change(db, task_id, actor, action, data):
    db.execute('INSERT INTO knowledge_gap_task_changes(id,task_id,actor_id,action,data) VALUES (%s,%s,%s,%s,%s)',
               (str(uuid4()), task_id, actor.id, action, Jsonb(data)))


def verification_view(db, actor, row, *, resolve_solution=None):
    solution = (resolve_solution(row['document_id'], row['document_version'])
                if resolve_solution else solution_view(db, actor, row['document_id'], row['document_version']))
    return {key: row[key] for key in ('id', 'task_id', 'status', 'policy', 'failure_code',
                                      'created_at', 'finished_at')} | {
        'evaluation': evaluation_view(row['evaluation']) if row['evaluation'] else None,
        'retrieval_status': (row['retrieval'] or {}).get('status'),
        'solution': solution, 'solution_visibility': 'readable' if solution else 'unavailable',
    }


def task_view(db, actor, row, *, history=False):
    cache: dict[tuple[str | None, str | None], dict | None] = {}

    def resolve_solution(doc_id, ver):
        key = (doc_id, ver)
        if key not in cache:
            cache[key] = solution_view(db, actor, doc_id, ver)
        return cache[key]

    view = {key: row[key] for key in ('id', 'gap_id', 'assignee_id', 'created_by', 'status', 'note',
                                     'revision', 'created_at', 'updated_at')}
    view['solution'] = resolve_solution(row['document_id'], row['document_version'])
    view['solution_visibility'] = 'readable' if view['solution'] else 'unavailable'
    if history:
        changes = db.execute('SELECT * FROM knowledge_gap_task_changes WHERE task_id=%s ORDER BY created_at,id',
                             (row['id'],)).fetchall()
        view['changes'] = [{key: change[key] for key in ('id', 'actor_id', 'action', 'created_at')} | {
            'status': change['data'].get('status'), 'note': change['data'].get('note'),
            'assignee_id': change['data'].get('assignee_id'),
            'solution': resolve_solution(change['data'].get('document_id'),
                                         change['data'].get('document_version')),
        } for change in changes]
        view['verifications'] = [
            verification_view(db, actor, item, resolve_solution=resolve_solution)
            for item in db.execute(
                'SELECT * FROM knowledge_gap_verifications WHERE task_id=%s ORDER BY created_at,id',
                (row['id'],),
            ).fetchall()
        ]
    return view
