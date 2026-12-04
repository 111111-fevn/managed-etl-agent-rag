"""Manual chunk replacement creates a full immutable, atomically published revision."""
from knowledge_platform.knowledge.worker import ImportWorker
from test_knowledge_http import settings, admin, upload
from test_knowledge_permissions import member


def test_manual_chunk_revision_preserves_old_publication_and_marks_derived_source(admin, settings):
    text = "退款申请须在七天内提交。" * 70
    task = upload(admin, text).json()["items"][0]
    worker = ImportWorker(settings)
    assert worker.run_once(task_id=task["id"])
    document_id = task["document_id"]
    row = next(item for item in admin.get("/api/documents?view=manage").json()["items"]
               if item["id"] == document_id)
    assert admin.put(f"/api/documents/{document_id}/acl", json={"revision": row["revision"], "global": True}).status_code == 200
    before = admin.get(f"/api/documents/{document_id}").json()
    chunks = admin.get(f"/api/documents/{document_id}/chunks").json()["items"]
    assert len(chunks) > 1
    first = chunks[0]
    endpoint = f"/api/documents/{document_id}/chunks/{first['id']}"
    command = {"revision": before["revision"], "chunk_version": first["chunk_version"],
               "text": "退款申请须在十四天内提交。"}
    outsider, _ = member(admin, settings, ["knowledge:update", "knowledge:read"])
    assert outsider.put(endpoint, json=command).status_code == 404
    outsider.close()
    response = admin.put(endpoint, json=command)
    assert response.status_code == 202, response.text
    assert admin.put(endpoint, json=command).status_code == 409
    pending = response.json()["items"][0]
    assert admin.get(f"/api/documents/{document_id}/chunks").json()["items"] == chunks
    assert worker.run_once(task_id=pending["id"])
    assert admin.get(f"/api/tasks/{pending['id']}").json()["status"] == "ready"
    after = admin.get(f"/api/documents/{document_id}").json()
    revised = admin.get(f"/api/documents/{document_id}/chunks").json()["items"]
    assert after["published_version"] != before["published_version"]
    assert after["content"] == text
    assert len(revised) == len(chunks)
    assert revised[0]["text"] == command["text"]
    assert [item["text"] for item in revised[1:]] == [item["text"] for item in chunks[1:]]
    assert {item["chunk_version"] for item in revised}.isdisjoint({item["chunk_version"] for item in chunks})
    source = revised[0]["source"]
    assert source["edited"] is True and source["alignment"] == "edited"
    assert source["body_span"] is None and source["catalog"] == []
    assert source["derived_from"]["document_version"] == before["published_version"]
    audits = admin.get(f"/api/documents/{document_id}/audits").json()["items"]
    assert [entry["action"] for entry in audits].count("chunks") == 1
    assert command["text"] not in str(audits)
