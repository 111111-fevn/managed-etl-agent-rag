"""Calibrated BGE-M3 cosine gate, independent of fusion rank scores."""
import re
from .access import read_predicate
from ..knowledge.access import ActiveReadScope
from ..knowledge.index import SourceIndex, PlatformEmbeddingAdapter
from .matching import normalize

RULE = 'faq-bge-m3-1024-cosine-v1'
MIN_COSINE = .86
MIN_MARGIN = .04
_IDENTIFIERS = re.compile(r'[a-z]+[-_.]?\d[a-z0-9_.-]*', re.I)
_NEGATIONS = ('不', '没', '无', '非', '禁止', '不能', '不要')


def semantic_match(settings, actor, question, *, runtime, begin_call, close_call, remaining):
    from ..db import connect
    faq_sql, faq_args = read_predicate(actor)
    with connect(settings) as db:
        kb_row = db.execute(
            f"""SELECT k.active_snapshot_id,
            COALESCE((SELECT jsonb_object_agg(f.id,f.published_version)
                      FROM faqs f WHERE f.kb_id=k.id AND f.cache_enabled AND {faq_sql}),'{{}}'::jsonb) AS faq_versions
            FROM knowledge_bases k WHERE k.id='default'""",
            faq_args,
        ).fetchone()
    if not kb_row or not kb_row['faq_versions'] or kb_row['active_snapshot_id'] is None:
        return None
    profile = runtime.profile()
    # Other encoders have no calibrated rule: they remain searchable through normal retrieval.
    if (profile['model'], profile['dimension']) != ('bge-m3', 1024):
        return None
    active = ActiveReadScope('default', kb_row['active_snapshot_id'], {}, kb_row['faq_versions'])
    call_id, sink = begin_call()
    received = []
    def receipt_sink(request_id, receipt):
        sink(request_id, receipt)
        received.append(receipt)
    adapter = PlatformEmbeddingAdapter(runtime, settings, receipt_sink=receipt_sink)
    index = SourceIndex(settings, adapter_for_scheme=lambda scheme: adapter)
    result = index.store.search_faq_vector(question, knowledge_base_id=active.knowledge_base_id,
        scope=index.source_scope(active), top_k=2, remaining=remaining)
    if not received:
        close_call(call_id, receipt=None, outcome='unknown', error_code='faq_embedding_unconfirmed')
    if result.status != 'success' or not result.candidates:
        return None
    top = result.candidates[0]
    if top.raw_score < MIN_COSINE:
        return None
    if len(result.candidates)>1 and top.raw_score-result.candidates[1].raw_score < MIN_MARGIN:
        return None
    candidates = (top.content.standard_question, *top.content.similar_questions)
    text = normalize(question)
    identifiers = set(_IDENTIFIERS.findall(text))
    negations = {n for n in _NEGATIONS if n in text}
    # Model numbers and negation change the requested fact even when cosine stays high.
    if not any(
        identifiers == set(_IDENTIFIERS.findall(norm_q := normalize(q)))
        and negations == {n for n in _NEGATIONS if n in norm_q}
        for q in candidates
    ):
        return None
    with connect(settings) as db:
        row = db.execute(
            f'SELECT f.*,v.question,v.answer,v.variants,v.snapshot_id FROM faqs f '
            'JOIN faq_versions v ON v.faq_id=f.id AND v.version=f.published_version '
            f'WHERE f.id=%s AND f.published_version=%s AND f.cache_enabled AND {faq_sql}',
            [top.content.identity.item_id, top.content.identity.version, *faq_args],
        ).fetchone()
    if row is None:
        return None
    return {**row, 'path':'faq_semantic','cache_hit':False,'rule_version':RULE,
            'scheme_identity':top.scheme_identity,'score':top.raw_score,
            'threshold':MIN_COSINE,'margin':MIN_MARGIN}
