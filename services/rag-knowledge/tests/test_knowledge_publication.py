"""Real source publication failure and post-send receipt failure at public adapters."""
from uuid import uuid4

from knowledge_platform.auth import load_identity
from knowledge_platform.db import connect
from knowledge_platform.models import ModelRuntime
from knowledge_platform.knowledge.index import SourceIndex, PlatformEmbeddingAdapter
from knowledge_platform.knowledge.ingestion import records_from_manifest
from knowledge_platform.knowledge.worker import ImportWorker
from test_knowledge_http import settings, admin, upload


def grant(admin, doc_id):
    row = next(r for r in admin.get('/api/documents?view=manage').json()['items'] if r['id'] == doc_id)
    result = admin.put(f'/api/documents/{doc_id}/acl', json={'revision':row['revision'], 'global':True})
    assert result.status_code == 200


def test_source_commit_platform_failure_keeps_old_active_and_reconciles_without_reencoding(admin, settings):
    first = upload(admin, '退款型号 AX-100 必须七天内提交。', 'first.txt').json()['items'][0]
    grant(admin, first['document_id'])
    worker = ImportWorker(settings)
    assert worker.run_once(task_id=first['id'])
    second = upload(admin, '清关需要商业发票和装箱单。', 'second.txt').json()['items'][0]
    grant(admin, second['document_id'])

    class FailingFinalize(SourceIndex):
        def finalize_operation(self, guard, operation):
            raise RuntimeError('injected_platform_commit_failure')

    worker.index = FailingFinalize(settings)
    assert worker.run_once(task_id=second['id'])
    assert admin.get(f"/api/tasks/{second['id']}").json()['status'] == 'indexing'
    assert admin.get(f"/api/documents/{second['document_id']}").status_code == 404
    assert 'AX-100' in admin.get(f"/api/documents/{first['document_id']}").json()['content']

    class ReconcileOnly(SourceIndex):
        def index_document(self, *args, **kwargs):
            raise AssertionError('reconciliation must not reencode published content')

    restarted = ImportWorker(settings)
    restarted.index = ReconcileOnly(settings)
    assert restarted.run_once(task_id=second['id'])
    assert admin.get(f"/api/tasks/{second['id']}").json()['status'] == 'ready'
    assert '清关' in admin.get(f"/api/documents/{second['document_id']}").json()['content']
    assert 'AX-100' in admin.get(f"/api/documents/{first['document_id']}").json()['content']
    # Public source routes verify both actual resources and the same current authorization pin.
    with connect(settings) as db:
        db.autocommit = True
        identity = load_identity(db, admin.get('/api/auth/me').json()['id'])
        index = SourceIndex(settings)
        active = index.pin_active(db, identity)
        scope = index.source_scope(active)
        adapter = PlatformEmbeddingAdapter(ModelRuntime(db, settings), settings)
        bm25 = index.store.search_bm25('AX-100', knowledge_base_id='default', scope=scope, exact_terms=('AX-100',))
        assert bm25.status == 'success' and {r.content.identity.document_id for r in bm25.candidates} == {first['document_id']}
        vector = index.store.query('退款申请应在几天内提交', adapter=adapter, knowledge_base_id='default', scope=scope, limit=3)
        assert vector.status == 'success' and vector.candidates
        assert {r.content.identity.document_id for r in vector.candidates} <= {first['document_id'], second['document_id']}


def persist_initial_embedding_settings(admin, settings):
    profile = {"base_url": "http://127.0.0.1:18081/v1", "model": "bge-m3", "dimension": 1024}
    current = admin.get("/api/settings").json()
    assert all(current["embedding"]["sources"][field] == "env" for field in profile)
    locked = admin.put("/api/settings", json={"expected_revision": current["revision"], "embedding": profile})
    assert locked.status_code == 409, locked.text
    # The app and worker share this Settings instance. Persist the original TEI
    # values through the settings API before creating any document.
    for field in profile:
        setattr(settings, f"embedding_{field}", None)
    saved = admin.put("/api/settings", json={"expected_revision": current["revision"], "embedding": profile})
    assert saved.status_code == 200, saved.text
    assert all(saved.json()["embedding"]["sources"][field] == "db" for field in profile)
    return profile


def active_generation(settings):
    # One statement observes the active profile and its snapshot together.
    with connect(settings) as db:
        return db.execute("SELECT k.active_snapshot_id,k.active_embedding_profile,s.manifest "
                          "FROM knowledge_bases k JOIN retrieval.snapshots s "
                          "ON s.knowledge_base_id=k.id AND s.snapshot_id=k.active_snapshot_id "
                          "WHERE k.id='default'").fetchone()


def assert_vector_documents(admin, settings, document_ids, model):
    with connect(settings) as db:
        db.autocommit = True
        identity = load_identity(db, admin.get('/api/auth/me').json()['id'])
        index = SourceIndex(settings)
        scope = index.source_scope(index.pin_active(db, identity))
        runtime = ModelRuntime(db, settings)
        assert runtime.profile()["model"] == model
        adapter = PlatformEmbeddingAdapter(runtime, settings)
        hits = index.store.query("退款需要多少天，清关需要什么材料", adapter=adapter,
                                 knowledge_base_id="default", scope=scope, limit=5)
    assert hits.status == "success", hits
    assert {hit.content.identity.document_id for hit in hits.candidates} == set(document_ids)


def test_http_reindex_rebuilds_all_published_documents_before_switch(admin, settings):
    original = persist_initial_embedding_settings(admin, settings)
    worker = ImportWorker(settings)
    published = []
    for text, name in (("首份资料说明退款期限为七天。", "first.txt"),
                       ("第二份资料说明清关需要商业发票和装箱单。", "second.txt")):
        response = upload(admin, text, name)
        assert response.status_code == 202, response.text
        task = response.json()["items"][0]
        grant(admin, task["document_id"])
        assert worker.run_once(task_id=task["id"])
        done = admin.get(f"/api/tasks/{task['id']}").json()
        assert done["status"] == "ready", done
        published.append(task)
    first, second = published
    document_ids = [task["document_id"] for task in published]
    old = active_generation(settings)
    old_version = admin.get(f"/api/documents/{second['document_id']}").json()["published_version"]
    profile = {**original, "model": "bge-m3-reindex-test"}
    path = f"/api/documents/{second['document_id']}/reindex"
    headers = {"Idempotency-Key": str(uuid4())}

    settings.embedding_model = original["model"]
    try:
        locked = admin.post(path, json=profile, headers=headers)
        assert locked.status_code == 409, locked.text
        assert "环境" in locked.json()["detail"]
    finally:
        settings.embedding_model = None
    response = admin.post(path, json=profile, headers=headers)
    assert response.status_code == 202, response.text
    reindex = response.json()["items"][0]
    repeated = admin.post(path, json=profile, headers=headers)
    assert repeated.status_code == 202, repeated.text
    assert repeated.json()["items"][0]["id"] == reindex["id"]
    conflict = admin.post(path, json={**profile, "model": "different-model"}, headers=headers)
    assert conflict.status_code == 409, conflict.text

    assert active_generation(settings) == old
    assert admin.get(f"/api/documents/{second['document_id']}").json()["published_version"] == old_version
    assert_vector_documents(admin, settings, document_ids, original["model"])
    assert worker.run_once(task_id=reindex["id"])
    done = admin.get(f"/api/tasks/{reindex['id']}").json()
    assert done["status"] == "ready", done
    new = active_generation(settings)
    assert new["active_snapshot_id"] != old["active_snapshot_id"]
    assert {field: new["active_embedding_profile"][field] for field in profile} == profile
    binding = new["manifest"]["index_options"]["vector"]
    assert binding["scheme"]["model"] == profile["model"]
    assert binding["scheme"]["dimensions"] == 1024
    assert len(binding["identities"]) == len(old["manifest"]["index_options"]["vector"]["identities"])
    assert_vector_documents(admin, settings, document_ids, profile["model"])
    assert "七天" in admin.get(f"/api/documents/{first['document_id']}").json()["content"]
    document = admin.get(f"/api/documents/{second['document_id']}").json()
    assert document["published_version"] != old_version
    chunks = admin.get(f"/api/documents/{second['document_id']}/chunks")
    assert chunks.status_code == 200, chunks.text
    assert chunks.json()["items"] and chunks.json()["total"] > 0
    assert all(chunk["document_version"] == document["published_version"] for chunk in chunks.json()["items"])
    assert "商业发票" in "".join(chunk["text"] for chunk in chunks.json()["items"])


def test_http_reindex_dimension_mismatch_keeps_old_generation_readable_and_searchable(admin, settings):
    original = persist_initial_embedding_settings(admin, settings)
    response = upload(admin, "现有资料说明退款期限为七天，清关需要商业发票。", "first.txt")
    assert response.status_code == 202, response.text
    first = response.json()["items"][0]
    grant(admin, first["document_id"])
    worker = ImportWorker(settings)
    assert worker.run_once(task_id=first["id"])
    ready = admin.get(f"/api/tasks/{first['id']}").json()
    assert ready["status"] == "ready", ready
    old = active_generation(settings)
    old_document = admin.get(f"/api/documents/{first['document_id']}").json()
    response = admin.post(f"/api/documents/{first['document_id']}/reindex",
                          json={**original, "dimension": 1536}, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 202, response.text
    reindex = response.json()["items"][0]
    assert worker.run_once(task_id=reindex["id"])
    failed = admin.get(f"/api/tasks/{reindex['id']}").json()
    assert failed["status"] == "failed" and failed["error_code"] == "embedding_unknown", failed
    assert active_generation(settings) == old
    document = admin.get(f"/api/documents/{first['document_id']}")
    assert document.status_code == 200, document.text
    assert document.json()["published_version"] == old_document["published_version"]
    assert "七天" in document.json()["content"]
    assert_vector_documents(admin, settings, [first["document_id"]], original["model"])


def test_receipt_persistence_failure_after_real_inference_is_unknown_and_never_resent(admin, settings):
    task = upload(admin, '测试已经计费但回执无法保存的真实请求。', 'receipt.txt').json()['items'][0]
    calls = []
    def receipt_failure(request_id, receipt):
        calls.append((request_id, receipt))
        raise RuntimeError('injected_receipt_storage_failure')

    class FailingReceipt(SourceIndex):
        def index_document(self, records, adapter, **kwargs):
            adapter.receipt_sink = receipt_failure
            return super().index_document(records, adapter, **kwargs)

    worker = ImportWorker(settings)
    worker.index = FailingReceipt(settings)
    assert worker.run_once(task_id=task['id'])
    failed = admin.get(f"/api/tasks/{task['id']}").json()
    assert failed['status'] == 'failed' and failed['error_code'] == 'embedding_unknown'
    assert len(calls) == 1 and calls[0][1]['outcome'] == 'succeeded'
    prepared = worker.load_task(task['id'])
    with connect(settings) as db:
        db.autocommit = True
        adapter = PlatformEmbeddingAdapter(ModelRuntime(db, settings), settings, receipt_sink=receipt_failure)
        result = SourceIndex(settings).index_document(records_from_manifest(prepared['chunk_manifest']), adapter)
    assert all(item.status == 'unknown' for item in result.items)
    assert len(calls) == 1
    assert failed['error_message'] == '模型请求结果尚未确定，等待安全处理'
