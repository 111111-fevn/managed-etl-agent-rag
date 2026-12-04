"""HTTP verification for immutable knowledge body revisions and publication."""
from uuid import uuid4

from fastapi.testclient import TestClient

from knowledge_platform.app import create_app
from knowledge_platform.db import connect
from knowledge_platform.knowledge.worker import ImportWorker
from test_knowledge_http import settings, admin, upload, PASSWORD
from test_knowledge_permissions import member


def test_body_revision_is_authorized_optimistic_and_atomically_published(admin, settings):
    task = upload(admin, "旧正文：退款申请须在七天内提交。型号 AX-100。").json()["items"][0]
    assert ImportWorker(settings).run_once(task_id=task["id"])
    document_id = task["document_id"]
    row = next(item for item in admin.get("/api/documents?view=manage").json()["items"]
               if item["id"] == document_id)
    assert admin.put(f"/api/documents/{document_id}/acl", json={"revision": row["revision"], "global": True}).status_code == 200
    row = next(item for item in admin.get("/api/documents?view=manage").json()["items"]
               if item["id"] == document_id)
    assert "旧正文" in admin.get(f"/api/documents/{document_id}").json()["content"]

    editor, editor_user = member(admin, settings, ["knowledge:update", "knowledge:read"])
    assert admin.put(f"/api/documents/{document_id}/managers", json={
        "revision": row["revision"], "manager_ids": [admin.get("/api/auth/me").json()["id"], editor_user["id"]]
    }).status_code == 200
    row = next(item for item in admin.get("/api/documents?view=manage").json()["items"]
               if item["id"] == document_id)
    assert admin.put(f"/api/documents/{document_id}/acl", json={
        "revision": row["revision"], "user_ids": [admin.get("/api/auth/me").json()["id"], editor_user["id"]]
    }).status_code == 200
    row = next(item for item in admin.get("/api/documents?view=manage").json()["items"]
               if item["id"] == document_id)
    revision = row["revision"]
    pending = editor.put(f"/api/documents/{document_id}/content", json={
        "revision": revision, "title": "并发修订", "content": "并发修改的正文。"
    })
    assert pending.status_code == 202, pending.text
    assert editor.put(f"/api/documents/{document_id}/content", json={
        "revision": revision, "content": "覆盖"
    }).status_code == 409
    pending_row = next(item for item in admin.get("/api/documents?view=manage").json()["items"]
                       if item["id"] == document_id)
    status_change = admin.put(f"/api/documents/{document_id}/status", json={
        "revision": pending_row["revision"], "enabled": False
    })
    assert status_change.status_code == 200, status_change.text
    assert admin.get(f"/api/documents/{document_id}").status_code == 404

    task = pending.json()["items"][0]
    assert ImportWorker(settings).run_once(task_id=task["id"])
    assert admin.get(f"/api/documents/{document_id}").status_code == 404
    current_row = next(item for item in admin.get("/api/documents?view=manage").json()["items"]
                       if item["id"] == document_id)
    assert admin.put(f"/api/documents/{document_id}/status", json={
        "revision": current_row["revision"], "enabled": True
    }).status_code == 200
    published = admin.get(f"/api/documents/{document_id}").json()
    assert published["published_version"] == task["document_version"]
    assert published["pending_version"] is None
    assert published["title"] == "并发修订"
    assert published["content"] == "并发修改的正文。"
    assert editor.get(f"/api/documents/{document_id}/audits").status_code == 403
    audits = admin.get(f"/api/documents/{document_id}/audits").json()["items"]
    assert [item["action"] for item in audits].count("content") == 1
    assert "旧正文" not in str(audits)
    with connect(settings) as db:
        versions = db.execute("SELECT title,body FROM knowledge_document_versions WHERE document_id=%s ORDER BY created_at",
                              (document_id,)).fetchall()
    assert [(item["title"], item["body"][:3]) for item in versions] == [
        ("refund.txt", "旧正文"), ("并发修订", "并发修")]
    editor.close()


def test_disable_and_logical_delete_immediately_restrict_reads(admin, settings):
    task = upload(admin, "治理状态不得绕过当前有效标志。", key=str(uuid4())).json()["items"][0]
    assert ImportWorker(settings).run_once(task_id=task["id"])
    document_id = task["document_id"]
    row = next(item for item in admin.get("/api/documents?view=manage").json()["items"]
               if item["id"] == document_id)
    assert admin.put(f"/api/documents/{document_id}/acl", json={"revision": row["revision"], "global": True}).status_code == 200
    row = next(item for item in admin.get("/api/documents?view=manage").json()["items"]
               if item["id"] == document_id)
    disabled = admin.put(f"/api/documents/{document_id}/status", json={"revision": row["revision"], "enabled": False})
    assert disabled.status_code == 200, disabled.text
    assert admin.get(f"/api/documents/{document_id}").status_code == 404
    assert admin.get(f"/api/documents/{document_id}/download").status_code == 404
    assert admin.delete(f"/api/documents/{document_id}?revision={disabled.json()['revision']}").status_code == 200
    assert admin.get(f"/api/documents/{document_id}").status_code == 404


def test_cancel_pending_revision_and_abandon_safe_failure_allow_another_revision(admin, settings):
    from knowledge_platform.knowledge.index import SourceIndex

    task = upload(admin, "旧版正文在放弃修订后仍可读取。").json()["items"][0]
    worker = ImportWorker(settings)
    assert worker.run_once(task_id=task["id"])
    document_id = task["document_id"]
    path = f"/api/documents/{document_id}"
    row = next(item for item in admin.get("/api/documents?view=manage").json()["items"]
               if item["id"] == document_id)
    assert admin.put(f"{path}/acl", json={"revision": row["revision"], "global": True}).status_code == 200
    original = admin.get(path).json()

    for fail_before_cancel in (False, True):
        current = admin.get(path).json()
        response = admin.put(f"{path}/content", json={"revision": current["revision"], "content": "待放弃的新正文。"})
        assert response.status_code == 202, response.text
        pending = response.json()["items"][0]
        if fail_before_cancel:
            maximum = settings.knowledge_max_chunks
            settings.knowledge_max_chunks = 0
            try:
                assert worker.run_once(task_id=pending["id"])
            finally:
                settings.knowledge_max_chunks = maximum
            failed = admin.get(f"/api/tasks/{pending['id']}").json()
            assert failed["status"] == "failed" and failed["recovery_state"] == "none", failed
            assert failed["error_code"] == "chunk_budget_exceeded", failed
        before_cancel = admin.get(path).json()
        response = admin.post(f"/api/tasks/{pending['id']}/cancel", json={"reason": "放弃本次修订"})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "cancelled"
        current = admin.get(path).json()
        assert current["pending_version"] is None
        assert current["revision"] == before_cancel["revision"] + 1
        assert current["published_version"] == original["published_version"]
        assert current["content"] == original["content"]
        assert admin.post(f"/api/tasks/{pending['id']}/cancel", json={}).status_code == 200

    response = admin.put(f"{path}/content", json={"revision": current["revision"], "content": "回执丢失的修订正文。"})
    assert response.status_code == 202, response.text
    pending = response.json()["items"][0]

    class LostReceipt(SourceIndex):
        def index_document(self, records, adapter, **kwargs):
            def lose_receipt(request_id, receipt):
                raise RuntimeError("injected_revision_receipt_loss")
            adapter.receipt_sink = lose_receipt
            return super().index_document(records, adapter, **kwargs)

    worker.index = LostReceipt(settings)
    assert worker.run_once(task_id=pending["id"])
    failed = admin.get(f"/api/tasks/{pending['id']}").json()
    assert failed["status"] == "failed" and failed["recovery_state"] == "awaiting_adjudication", failed
    response = admin.post(f"/api/tasks/{pending['id']}/cancel", json={"reason": "未知结果不能放弃"})
    assert response.status_code == 409, response.text
    current = admin.get(path).json()
    assert current["pending_version"] == pending["document_version"]
    assert current["published_version"] == original["published_version"]
    assert current["content"] == original["content"]
    audits = admin.get(f"{path}/audits").json()["items"]
    assert sum(item["action"] == "cancel" for item in audits) == 2
