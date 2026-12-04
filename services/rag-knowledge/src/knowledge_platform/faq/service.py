"""FAQ publication: prepare immutable retrieval resources before an atomic live switch."""
from uuid import uuid4
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from psycopg.types.json import Jsonb
from app.models.embedding import IndexSchemeVersion
from ..db import connect
from ..models import ModelRuntime
from ..organization import organization_change, check_revision, audit
from ..knowledge.access import current_actor, can_read_current, read_predicate as document_read_predicate, require
from ..knowledge.service import ACL, ACLChange
from ..knowledge.index import SourceIndex, PlatformEmbeddingAdapter, retrieval
from .access import read_predicate, readable, maintained


class SourceRef(BaseModel):
    model_config = ConfigDict(extra='forbid')
    document_id: str
    document_version: str


class PublishFAQ(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=0)
    question: str = Field(min_length=1, max_length=500)
    answer: str = Field(min_length=1, max_length=20000)
    variants: list[str] = Field(default_factory=list, max_length=30)
    acl: ACL
    source_refs: list[SourceRef] | None = None
    candidate_id: str | None = None
    candidate_revision: int | None = None


class CacheChange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(gt=0)
    cache_enabled: bool


class EnabledChange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(gt=0)
    enabled: bool


def change_option(db, actor, faq_id, body, field):
    permission = 'faq:cache' if field == 'cache_enabled' else 'faq:update'
    with organization_change(db, actor, permission) as fresh:
        row = maintained(db, fresh, faq_id, lock=True)
        check_revision(row, body.revision)
        value = getattr(body, field)
        db.execute(f'UPDATE faqs SET {field}=%s,revision=revision+1,updated_at=now() WHERE id=%s', (value, faq_id))
        audit(db, fresh, 'faq', faq_id, field, {field:row[field]}, {field:value})
    return {'id':faq_id, 'revision':body.revision+1, field:value}


class Revision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(gt=0)


def acl_view(db, row):
    result = {'global': row['acl_global']}
    for kind in ('department','role','user'):
        result[kind+'_ids'] = [r['subject_id'] for r in db.execute(
            f'SELECT subject_id FROM faq_acl_{kind}s WHERE faq_id=%s ORDER BY subject_id', (row['id'],))]
    return result


def _acl_views(db, rows):
    acls = {
        row['id']: {'global': row['acl_global'], 'department_ids': [], 'role_ids': [], 'user_ids': []}
        for row in rows
    }
    if not rows:
        return acls
    faq_ids = [row['id'] for row in rows]
    for kind in ('department', 'role', 'user'):
        for item in db.execute(
            f'SELECT faq_id,subject_id FROM faq_acl_{kind}s WHERE faq_id=ANY(%s::text[]) ORDER BY faq_id,subject_id',
            (faq_ids,),
        ):
            acls[item['faq_id']][kind + '_ids'].append(item['subject_id'])
    return acls


def write_acl(db, faq_id, acl):
    db.execute('UPDATE faqs SET acl_global=%s WHERE id=%s', (acl.global_,faq_id))
    for kind in ('department','role','user'):
        db.execute(f'DELETE FROM faq_acl_{kind}s WHERE faq_id=%s',(faq_id,))
        subjects = sorted(set(getattr(acl, kind + '_ids')))
        if subjects:
            db.execute(f'INSERT INTO faq_acl_{kind}s(faq_id,subject_id) SELECT %s,unnest(%s::text[])', (faq_id, subjects))


def _readable_sources_map(db, actor, refs):
    doc_ids = list({ref['document_id'] for ref in refs if ref.get('document_id')})
    if not doc_ids:
        return {}
    doc_sql, doc_args = document_read_predicate(actor)
    rows = db.execute(
        'SELECT d.id,d.published_version,v.title,LEFT(COALESCE(v.body,\'\'),300) AS snippet '
        'FROM knowledge_documents d '
        'JOIN knowledge_document_versions v ON v.document_id=d.id AND v.version=d.published_version '
        f'WHERE d.id=ANY(%s::text[]) AND {doc_sql}',
        [doc_ids, *doc_args],
    ).fetchall()
    return {(r['id'], r['published_version']): (r['title'], r['snippet']) for r in rows}


def source_projection(db, actor, refs, *, preloaded=None):
    if not refs:
        return []
    readable_docs = _readable_sources_map(db, actor, refs) if preloaded is None else preloaded
    result = []
    for ref in refs:
        match = readable_docs.get((ref['document_id'], ref['document_version']))
        if match is not None:
            result.append({
                **ref,
                'title': match[0],
                'snippet': match[1],
                'download': f"/api/documents/{ref['document_id']}/download",
            })
    return result


def views(db, actor, rows):
    if not rows:
        return []
    missing_versions = [row for row in rows if 'question' not in row or 'source_refs' not in row]
    versions_by_faq = {}
    if missing_versions:
        faq_ids = [row['id'] for row in missing_versions]
        for v in db.execute(
            'SELECT v.* FROM faq_versions v JOIN faqs f ON f.id=v.faq_id AND f.published_version=v.version '
            'WHERE v.faq_id=ANY(%s::text[])',
            (faq_ids,),
        ).fetchall():
            versions_by_faq[(v['faq_id'], v['version'])] = v
    resolved_versions = [
        row if ('question' in row and 'source_refs' in row) else versions_by_faq[(row['id'], row['published_version'])]
        for row in rows
    ]
    acls = _acl_views(db, rows)
    all_refs = [ref for ver in resolved_versions for ref in (ver['source_refs'] or [])]
    preloaded_sources = _readable_sources_map(db, actor, all_refs)
    fields = ('id','kb_id','candidate_id','published_version','revision','acl_revision','status','enabled','cache_enabled','reviewed_by','updated_at')
    return [
        {
            **{k: row[k] for k in fields},
            'question': ver['question'],
            'answer': ver['answer'],
            'variants': ver['variants'],
            'acl': acls[row['id']],
            'source_refs': source_projection(db, actor, ver['source_refs'], preloaded=preloaded_sources),
        }
        for row, ver in zip(rows, resolved_versions)
    ]


def view(db,actor,row):
    return views(db, actor, [row])[0]


def list_suggestions(db, actor, *, q='', limit=8):
    require(actor, 'faq:read')
    predicate, args = read_predicate(actor, lifecycle=True)
    pattern = f'%{q}%'
    rows = db.execute(
        f'SELECT f.id,v.question,f.published_version FROM faqs f '
        'JOIN faq_versions v ON v.faq_id=f.id AND v.version=f.published_version '
        f'WHERE {predicate} AND (v.question ILIKE %s OR v.variants::text ILIKE %s) '
        'ORDER BY f.updated_at DESC LIMIT %s',
        [*args, pattern, pattern, limit],
    ).fetchall()
    return {'items': rows}


def list_faqs(db, actor, *, manage=False, q='', limit=50):
    require(actor,'faq:read')
    predicate,args=read_predicate(actor,lifecycle=not manage)
    scope = ''
    scope_args = []
    if manage:
        scope = ' AND (f.created_by=%s OR EXISTS('
        scope += 'SELECT 1 FROM faq_managers m WHERE m.faq_id=f.id AND m.user_id=%s))'
        scope_args = [actor.id, actor.id]
    rows=db.execute(f'SELECT f.*,v.question,v.answer,v.variants,v.source_refs FROM faqs f '
                    'JOIN faq_versions v ON v.faq_id=f.id AND v.version=f.published_version '
                    f'WHERE {predicate}{scope} AND (v.question ILIKE %s OR v.variants::text ILIKE %s) '
                    'ORDER BY f.updated_at DESC LIMIT %s',
                    [*args,*scope_args,'%'+q+'%','%'+q+'%',limit]).fetchall()
    return {'items': views(db, actor, rows)}


def candidate(db,actor,body,*,lock=False):
    if not body.candidate_id:
        return None
    from ..faq_mining.service import candidate_for_review
    raw,safe=candidate_for_review(db,actor,body.candidate_id,lock=lock)
    check_revision(raw,body.candidate_revision)
    if not safe['eligible'] or safe['review_stale'] or not raw['reviewed_by'] or raw['status'] != 'edited':
        raise HTTPException(409,'候选需在当前范围重新审核')
    return safe


def validate_sources(db, actor, refs):
    for ref in refs:
        if not can_read_current(db,actor,ref['document_id'],ref['document_version']):
            raise HTTPException(404,'资源不存在')


def publish(db,actor,settings,body,faq_id=None):
    actor=current_actor(db,actor)
    require(actor,'faq:publish'); require(actor,'faq:acl')
    old=None
    review=None
    if faq_id:
        require(actor,'faq:update')
        old=maintained(db,actor,faq_id)
        check_revision(old,body.revision)
        if body.candidate_id and body.candidate_id != old['candidate_id']:
            raise HTTPException(409,'候选关联不可更改')
    else:
        require(actor,'faq:create')
        if body.revision != 0:
            raise HTTPException(409,'新 FAQ 期望版本应为零')
        review=candidate(db,actor,body)
        faq_id=str(uuid4())
    if body.source_refs is None:
        refs=db.execute('SELECT source_refs FROM faq_versions WHERE faq_id=%s AND version=%s',
                         (faq_id,old['published_version'])).fetchone()['source_refs'] if old else []
        if review:
            refs=[dict(document_id=doc,document_version=version) for doc,version in sorted({
                (item['document_id'],item['document_version']) for item in review['evidence']})]
    else:
        refs=[r.model_dump() for r in body.source_refs]
        validate_sources(db,actor,refs)
    db.commit()  # Release identity lock while the provider prepares resources.
    version=str(uuid4()); snapshot=str(uuid4()); kb='default'
    index=SourceIndex(settings)
    with connect(settings) as runtime_db:
        adapter=PlatformEmbeddingAdapter(ModelRuntime(runtime_db,settings),settings)
        scheme=IndexSchemeVersion(adapter.metadata)
        record=retrieval.FAQRecord(retrieval.FAQIdentity(kb,faq_id,version),body.question,
                    tuple(body.variants),body.answer,{}, {'kind':'faq'})
        outcome=index.store.index_faq((record,),adapter,max_batch_size=4,max_tokens=512,max_retries=0,
                                       token_counter=adapter.token_counter)
        if any(item.status != 'stored' for item in outcome.items):
            raise HTTPException(503,'FAQ 索引准备失败，原版本仍有效')
        with index.prepare_faq_snapshot(kb,snapshot,faq_id,record,adapter,scheme):
            with organization_change(db,actor,'faq:publish') as fresh:
                require(fresh,'faq:acl'); require(fresh,'faq:update' if old else 'faq:create')
                if old:
                    check_revision(maintained(db,fresh,faq_id,lock=True),body.revision)
                else:
                    candidate(db,fresh,body,lock=True)
                if body.source_refs is not None:
                    validate_sources(db,fresh,refs)
                # An immutable source snapshot is harmless until this transaction changes the platform pointer.
                index.store.publish(kb,snapshot)
                if old:
                    db.execute("UPDATE faqs SET published_version=%s,revision=revision+1,acl_revision=acl_revision+1,status='published',enabled=true,reviewed_by=%s,updated_at=now() WHERE id=%s",
                               (version,fresh.id,faq_id))
                else:
                    db.execute('INSERT INTO faqs(id,kb_id,candidate_id,created_by,published_version,reviewed_by) VALUES(%s,%s,%s,%s,%s,%s)',
                               (faq_id,kb,body.candidate_id,fresh.id,version,fresh.id))
                    db.execute('INSERT INTO faq_managers VALUES(%s,%s)',(faq_id,fresh.id))
                db.execute('INSERT INTO faq_versions(faq_id,version,question,answer,variants,source_refs,reviewed_by,snapshot_id) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',
                           (faq_id,version,body.question,body.answer,Jsonb(body.variants),Jsonb(refs),fresh.id,snapshot))
                write_acl(db,faq_id,body.acl)
                db.execute('UPDATE knowledge_bases SET active_snapshot_id=%s,revision=revision+1 WHERE id=%s',(snapshot,kb))
                if not old and body.candidate_id:
                    db.execute("UPDATE faq_candidates SET status='published',revision=revision+1,updated_at=now() WHERE id=%s",(body.candidate_id,))
                audit(db,fresh,'faq',faq_id,'publish',{'revision':body.revision}, {'version':version,'acl':body.acl.model_dump(by_alias=True)})
    row=db.execute('SELECT * FROM faqs WHERE id=%s',(faq_id,)).fetchone()
    try:
        readable(db,actor,faq_id)
    except HTTPException:
        return {k:row[k] for k in ('id','revision','published_version','status')}
    return view(db,actor,row)


def change_acl(db,actor,faq_id,body):
    with organization_change(db,actor,'faq:acl') as fresh:
        row=maintained(db,fresh,faq_id,lock=True); check_revision(row,body.revision)
        before=acl_view(db,row)
        write_acl(db,faq_id,body)
        db.execute('UPDATE faqs SET revision=revision+1,acl_revision=acl_revision+1,updated_at=now() WHERE id=%s',(faq_id,))
        audit(db,fresh,'faq',faq_id,'acl',before,body.model_dump(by_alias=True))
    return {'id':faq_id,'revision':body.revision+1}


def withdraw(db,actor,faq_id,revision):
    with organization_change(db,actor,'faq:delete') as fresh:
        row=maintained(db,fresh,faq_id,lock=True); check_revision(row,revision)
        db.execute("UPDATE faqs SET status='withdrawn',revision=revision+1,acl_revision=acl_revision+1,updated_at=now() WHERE id=%s",(faq_id,))
        audit(db,fresh,'faq',faq_id,'withdraw',{'revision':revision},{'status':'withdrawn'})
    return {'id':faq_id,'revision':revision+1,'status':'withdrawn'}
