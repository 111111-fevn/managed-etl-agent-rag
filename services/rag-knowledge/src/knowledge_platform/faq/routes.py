"""HTTP boundary for independent FAQ publication and authorized discovery."""
from dataclasses import asdict
from fastapi import APIRouter, HTTPException, Request, Query
from pydantic import BaseModel, Field
from psycopg import IntegrityError
from ..auth import CurrentUser
from ..db import Db
from ..models import ModelError, ModelRuntime
from ..knowledge.access import current_actor, require
from ..knowledge.index import SourceIndex, PlatformEmbeddingAdapter, retrieval, FAQIndexPreparationFailed
from . import service
from .access import readable

router=APIRouter(tags=['FAQ'])


class Search(BaseModel):
    question: str = Field(min_length=1,max_length=500)


@router.get('/faqs')
def list_faqs(db: Db,user: CurrentUser,view: str='read',q: str='',limit: int=Query(50,ge=1,le=100)):
    return service.list_faqs(db,user,manage=view=='manage',q=q,limit=limit)


@router.get('/faqs/suggestions')
def suggestions(db: Db,user: CurrentUser,q: str='',limit: int=Query(8,ge=1,le=20)):
    return service.list_suggestions(db, user, q=q, limit=limit)


@router.post('/faqs/search')
def search(body: Search,request: Request,db: Db,user: CurrentUser):
    actor=current_actor(db,user); require(actor,'faq:read')
    settings=request.app.state.settings
    adapter=PlatformEmbeddingAdapter(ModelRuntime(db,settings),settings)
    index=SourceIndex(settings,adapter_for_scheme=lambda scheme:adapter)
    active=index.pin_active(db,actor)
    db.commit()
    if not active.active_snapshot_id:
        return {'status':'complete','items':[],'routes':[]}
    result=index.query(body.question,active=active,config=retrieval.RetrievalConfig(parent_expansion=False))
    actor=current_actor(db,user)
    faq_ids = list({
        c.content.identity.item_id
        for c in result.candidates
        if isinstance(c.content.identity, retrieval.FAQIdentity)
    })
    doc_ids = list({
        c.content.identity.document_id
        for c in result.candidates
        if not isinstance(c.content.identity, retrieval.FAQIdentity)
    })
    faq_views_by_ver = {}
    if faq_ids:
        from .access import read_predicate as faq_predicate

        faq_sql, faq_args = faq_predicate(actor)
        faq_rows = db.execute(
            f'SELECT f.*,v.question,v.answer,v.variants,v.source_refs FROM faqs f '
            'JOIN faq_versions v ON v.faq_id=f.id AND v.version=f.published_version '
            f'WHERE f.id=ANY(%s::text[]) AND {faq_sql}',
            [faq_ids, *faq_args],
        ).fetchall()
        for row, projected in zip(faq_rows, service.views(db, actor, faq_rows)):
            faq_views_by_ver[(row['id'], row['published_version'])] = projected
    readable_doc_versions = set()
    if doc_ids:
        from ..knowledge.access import read_predicate as doc_predicate

        doc_sql, doc_args = doc_predicate(actor)
        for row in db.execute(
            f'SELECT d.id,d.published_version FROM knowledge_documents d '
            f'WHERE d.id=ANY(%s::text[]) AND {doc_sql}',
            [doc_ids, *doc_args],
        ).fetchall():
            readable_doc_versions.add((row['id'], row['published_version']))
    items=[]
    for candidate in result.candidates:
        identity=candidate.content.identity
        if isinstance(identity,retrieval.FAQIdentity):
            projected = faq_views_by_ver.get((identity.item_id, identity.version))
            if projected is None:
                continue
            items.append({'kind':'faq','faq_id':identity.item_id,'faq_version':identity.version,
                          'identity':identity.key,'snapshot_id':active.active_snapshot_id,**projected})
        else:
            if (identity.document_id, identity.document_version) in readable_doc_versions:
                items.append({'kind':'document','document_id':identity.document_id,'document_version':identity.document_version,
                              'identity':identity.key,'text':candidate.content.text})
    return {'status':result.status,'items':items,'routes':[{'method':r.method,'status':r.status} for r in result.routes]}


def publish(db,user,settings,body,faq_id=None):
    try:
        return service.publish(db,user,settings,body,faq_id)
    except FAQIndexPreparationFailed:
        raise HTTPException(503,'FAQ 索引准备失败，原版本仍有效') from None
    except IntegrityError:
        raise HTTPException(409,'授权主体或候选已被更新') from None
    except ModelError as exc:
        raise HTTPException(exc.status_code,exc.detail) from None


@router.post('/faqs',status_code=201)
def create(body: service.PublishFAQ,request: Request,db: Db,user: CurrentUser):
    return publish(db,user,request.app.state.settings,body)


@router.put('/faqs/{faq_id}')
def revise(faq_id: str,body: service.PublishFAQ,request: Request,db: Db,user: CurrentUser):
    return publish(db,user,request.app.state.settings,body,faq_id)


@router.get('/faqs/{faq_id}')
def read(faq_id: str,db: Db,user: CurrentUser):
    return service.view(db,user,readable(db,user,faq_id))


@router.post('/faqs/{faq_id}/withdraw')
def withdraw(faq_id: str,body: service.Revision,db: Db,user: CurrentUser):
    return service.withdraw(db,user,faq_id,body.revision)


@router.put('/faqs/{faq_id}/cache')
def cache(faq_id: str, body: service.CacheChange, db: Db, user: CurrentUser):
    return service.change_option(db, user, faq_id, body, 'cache_enabled')


@router.put('/faqs/{faq_id}/enabled')
def enabled(faq_id: str, body: service.EnabledChange, db: Db, user: CurrentUser):
    return service.change_option(db, user, faq_id, body, 'enabled')


@router.put('/faqs/{faq_id}/acl')
def acl(faq_id: str,body: service.ACLChange,db: Db,user: CurrentUser):
    return service.change_acl(db,user,faq_id,body)
