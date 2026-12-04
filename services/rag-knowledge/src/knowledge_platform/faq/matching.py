"""FAQ matches return version locators; live FAQ authority supplies every answer."""
import hashlib
import unicodedata
from .access import read_predicate

EXACT_RULE = 'faq-normalized-nfkc-casefold-v1'


def normalize(question):
    text = unicodedata.normalize('NFKC', question).casefold()
    return ''.join(c for c in text if not c.isspace()).rstrip('?!。！？，,；;')


def exact(db, actor, question):
    normalized = normalize(question)
    key = hashlib.sha256(normalized.encode()).hexdigest()
    predicate, args = read_predicate(actor)
    # Filter with the current independent ACL before inspecting either cache or questions.
    rows = db.execute(f'SELECT f.*,v.question,v.variants,v.answer,v.snapshot_id,c.faq_version AS cached_version '
        'FROM faqs f JOIN faq_versions v ON v.faq_id=f.id AND v.version=f.published_version '
        'LEFT JOIN faq_answer_cache c ON c.faq_id=f.id AND c.question_key=%s AND c.rule_version=%s '
        f'WHERE {predicate} AND f.cache_enabled ORDER BY f.id', [key, EXACT_RULE, *args]).fetchall()
    matches = [r for r in rows if any(normalize(q) == normalized for q in (r['question'], *r['variants']))]
    if len(matches) != 1:
        return None
    row = matches[0]
    return {**row, 'path':'faq_exact', 'cache_hit':row['cached_version'] == row['published_version'],
            'rule_version':EXACT_RULE, 'question_key':key, 'scheme_identity':None}


def remember(db, match):
    # No generated or partial answer enters this cache: only an already reviewed version locator.
    if match['path'] == 'faq_exact':
        db.execute('INSERT INTO faq_answer_cache(question_key,faq_id,faq_version,rule_version) VALUES(%s,%s,%s,%s) '
            'ON CONFLICT(question_key,faq_id) DO UPDATE SET faq_version=excluded.faq_version,rule_version=excluded.rule_version',
            (match['question_key'],match['id'],match['published_version'],match['rule_version']))
