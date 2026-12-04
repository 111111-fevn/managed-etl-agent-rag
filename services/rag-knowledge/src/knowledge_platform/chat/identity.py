"""Typed storage and public metadata for the two evidence resource kinds."""
from importlib import import_module
retrieval=import_module('app.modules.4_retrievalAndFusion')


def fields(identity):
    if isinstance(identity,retrieval.FAQIdentity):
        return {'kind':'faq','knowledge_base_id':identity.knowledge_base_id,
                'faq_id':identity.item_id,'faq_version':identity.version}
    return {'kind':'document','knowledge_base_id':identity.knowledge_base_id,
            'document_id':identity.document_id,'document_version':identity.document_version,
            'chunk_id':identity.chunk_id,'chunk_version':identity.chunk_version}


def from_row(row):
    if row['kind']=='faq':
        return retrieval.FAQIdentity(row['knowledge_base_id'],row['faq_id'],row['faq_version'])
    return retrieval.EvidenceIdentity(row['knowledge_base_id'],row['document_id'],row['document_version'],row['chunk_id'],row['chunk_version'])


def columns(identity):
    data=fields(identity)
    return tuple(data.get(k) for k in ('kind','knowledge_base_id','document_id','document_version','chunk_id','chunk_version','faq_id','faq_version'))
