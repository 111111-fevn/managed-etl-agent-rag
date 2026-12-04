"""Knowledge behavior through HTTP with real PostgreSQL and BGE inference."""
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from knowledge_platform.app import create_app
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import connect, migrate

PASSWORD = "t04-http-password-2026"


@pytest.fixture
def settings():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set TEST_DATABASE_URL to a disposable PostgreSQL database")
    config = Settings(database_url=dsn, jwt_secret="t04-http-jwt-secret-long-enough-2026", _env_file=None,
                      embedding_base_url="http://127.0.0.1:18081/v1", embedding_model="bge-m3",
                      embedding_dimension=1024,
                      model_endpoint_allowlist="http://127.0.0.1:18081/v1/embeddings",
                      knowledge_tokenizer_path=os.environ["KNOWLEDGE_TOKENIZER_PATH"])
    migrate(config)
    with connect(config) as db:
        db.execute("TRUNCATE knowledge_bases CASCADE")
        db.execute("INSERT INTO knowledge_bases(id) VALUES ('default')")
    return config


@pytest.fixture
def admin(settings):
    username = f"knowledge-{uuid4()}"
    bootstrap_admin(settings, username, PASSWORD, "知识管理员")
    with TestClient(create_app(settings)) as client:
        response = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        client.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
        yield client


def upload(client, text, name="refund.txt", key=None):
    return client.post("/api/documents/import", files={"files": (name, text.encode(), "text/plain")},
                       headers={"Idempotency-Key": key or str(uuid4())})


def test_configured_tokenizer_limits_do_not_truncate_ingestion(admin, settings, tmp_path):
    from tokenizers import Tokenizer
    from knowledge_platform.knowledge.worker import ImportWorker
    counter = Tokenizer.from_file(settings.knowledge_tokenizer_path)
    counter.enable_truncation(max_length=16)
    counter.enable_padding(length=32)
    path = tmp_path / 'configured-tokenizer.json'
    counter.save(str(path))
    settings.knowledge_tokenizer_path = str(path)
    task = upload(admin, '退款申请须在七天内提交。' * 70).json()['items'][0]
    assert ImportWorker(settings).run_once(task_id=task['id'])
    result = admin.get(f"/api/tasks/{task['id']}").json()
    assert result['status'] == 'ready', result
    counter.no_truncation()
    counter.no_padding()
    from knowledge_platform.db import connect
    with connect(settings) as db:
        manifest = db.execute('SELECT chunk_manifest FROM knowledge_document_versions WHERE document_id=%s',
                              (task['document_id'],)).fetchone()['chunk_manifest']
    assert len(manifest) > 1
    assert all(len(counter.encode(row['text']).ids) <= 480 for row in manifest)
    assert ''.join(row['text'] for row in manifest).count('退款') == 70


def test_batch_import_routes_formats_and_reports_partial_failure(admin, settings):
    from io import BytesIO
    from zipfile import ZipFile
    from knowledge_platform.knowledge.worker import ImportWorker

    docx = BytesIO()
    with ZipFile(docx, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\"><Default Extension=\"rels\" ContentType=\"application/vnd.openxmlformats-package.relationships+xml\"/><Override PartName=\"/word/document.xml\" ContentType=\"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml\"/></Types>")
        archive.writestr("_rels/.rels", "<Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\"><Relationship Id=\"rId1\" Type=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument\" Target=\"word/document.xml\"/></Relationships>")
        archive.writestr("word/document.xml", "<w:document xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\"><w:body><w:p><w:r><w:t>退款政策允许七天内申请。</w:t></w:r></w:p></w:body></w:document>")
    response = admin.post("/api/documents/import", files=[
        ("files", ("notes.md", b"# Markdown\n\nUseful policy.", "text/markdown")),
        ("files", ("guide.docx", docx.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")),
        ("files", ("spoof.pdf", b"ordinary text", "application/pdf")),
    ], headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["succeeded"] == 2 and body["failed"] == 1
    assert [item["status"] for item in body["items"]] == ["queued", "queued", "failed"]
    assert body["items"][0]["filename"] == "notes.md"
    assert body["items"][2]["error"] == "PDF 文件头不合法"
    queued = [item for item in body["items"] if item["status"] == "queued"]
    assert len({item["id"] for item in queued}) == 2
    for item in queued:
        assert ImportWorker(settings).run_once(task_id=item["id"])
        assert admin.get(f"/api/tasks/{item['id']}").json()["status"] == "ready"
    from knowledge_platform.db import connect
    docx_task = next(item for item in queued if item["filename"] == "guide.docx")
    with connect(settings) as db:
        version = db.execute("SELECT chunk_manifest FROM knowledge_document_versions WHERE document_id=%s",
                             (docx_task["document_id"],)).fetchone()
    assert "七天内申请" in "".join(row["text"] for row in version["chunk_manifest"])
    assert admin.get(f"/api/tasks/{docx_task['id']}").json()["status"] == "ready"


def test_batch_budget_allows_multiple_valid_files_but_rejects_one_oversized_file(settings):
    settings.knowledge_upload_bytes = 100_000
    settings.knowledge_batch_upload_bytes = 400_000
    username = f"batch-budget-{uuid4()}"
    bootstrap_admin(settings, username, PASSWORD, "批量管理员")
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
        response = client.post("/api/documents/import", files=[
            ("files", ("first.txt", b"a" * 90_000, "text/plain")),
            ("files", ("second.txt", b"b" * 90_000, "text/plain")),
        ], headers={"Idempotency-Key": str(uuid4())})
        assert response.status_code == 202, response.text
        assert response.json()["succeeded"] == 2
        assert upload(client, "x" * 100_001).status_code == 413


def test_txt_import_is_durable_idempotent_and_default_denied_until_explicit_grant(admin, settings):
    from knowledge_platform.knowledge.worker import ImportWorker
    key = str(uuid4())
    for invalid_key in (None, " " * 3, "x" * 201):
        headers = {"Idempotency-Key": invalid_key} if invalid_key is not None else {}
        assert admin.post("/api/documents/import", headers=headers,
                          files={"files": ("policy.txt", b"Policy text", "text/plain")}).status_code == 422
    assert admin.get("/api/tasks").json()["total"] == 0
    result = upload(admin, "退款申请须在七天内提交。型号 AX-100 的退货流程。", key=key)
    assert result.status_code == 202, result.text
    task = result.json()["items"][0]
    assert task["status"] == "queued"
    assert upload(admin, "退款申请须在七天内提交。型号 AX-100 的退货流程。", key=key).json()["items"][0]["id"] == task["id"]
    assert upload(admin, "changed", key=key).status_code == 409
    worker = ImportWorker(settings)
    assert worker.run_once(task_id=task["id"])
    done = admin.get(f"/api/tasks/{task['id']}")
    assert done.json()["status"] == "ready", done.text
    doc_id = task["document_id"]
    governance = admin.get("/api/documents?view=manage").json()["items"]
    row = next(row for row in governance if row["id"] == doc_id)
    assert row["title"] is None and not row["can_read"]
    assert admin.get(f"/api/documents/{doc_id}").status_code == 404
    assert admin.get("/api/documents").json()["total"] == 0
    granted = admin.put(f"/api/documents/{doc_id}/acl", json={"revision": row["revision"],
                        "global": True, "department_ids": [], "role_ids": [], "user_ids": []})
    assert granted.status_code == 200, granted.text
    content = admin.get(f"/api/documents/{doc_id}").json()
    assert "七天" in content["content"] and content["published_version"]
    chunks = admin.get(f"/api/documents/{doc_id}/chunks").json()["items"]
    assert chunks and chunks[0]["document_id"] == doc_id and chunks[0]["source"]
    assert admin.get(f"/api/documents/{doc_id}/download").content.decode().startswith("退款申请")
    # The next publication must keep the earlier document.
    second = upload(admin, "清关需要提供商业发票和装箱单。", "customs.txt").json()["items"][0]
    assert worker.run_once(task_id=second["id"])
    assert admin.get(f"/api/tasks/{second['id']}").json()["status"] == "ready"
    assert "七天" in admin.get(f"/api/documents/{doc_id}").json()["content"]
