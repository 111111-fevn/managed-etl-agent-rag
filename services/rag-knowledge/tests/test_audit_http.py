"""HTTP checks for audit scopes and content redaction against PostgreSQL."""
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from knowledge_platform.app import create_app
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import connect, migrate

PASSWORD = "audit-http-password-2468"


@pytest.fixture
def settings():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set TEST_DATABASE_URL to a disposable real PostgreSQL database")
    result = Settings(database_url=dsn, jwt_secret="a" * 48)
    migrate(result)
    return result


@pytest.fixture
def admin(settings):
    username = f"audit-admin-{uuid4()}"
    bootstrap_admin(settings, username, PASSWORD, "审计管理员")
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert login.status_code == 200, login.text
        client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
        yield client


def add_turn(settings, owner_id: str, *, request_id: str, question: str, retrieval: dict):
    conversation_id = str(uuid4())
    with connect(settings) as db:
        db.execute("INSERT INTO chat_conversations(id,owner_id) VALUES (%s,%s)", (conversation_id, owner_id))
        db.execute(
            "INSERT INTO chat_turns(request_id,owner_id,conversation_id,client_request_id,idempotency_key,"
            "request_fingerprint,message_id,question,identity_snapshot,retrieval,state,result_status,evidence_status) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'completed','completed','used')",
            (request_id, owner_id, conversation_id, str(uuid4()), str(uuid4()), "fingerprint", str(uuid4()),
             question, Jsonb({"authz_revision": 1}), Jsonb(retrieval)),
        )


def test_scope_limits_rows_and_hidden_candidate_count_before_page(admin, settings):
    identity = admin.get("/api/auth/me").json()
    auditor_role = admin.post("/api/roles", json={"name": f"audit-reader-{uuid4()}", "permissions": ["audit:read"]}).json()
    auditor = admin.post("/api/users", json={"username": f"audit-reader-{uuid4()}", "display_name": "审计员",
                                              "password": PASSWORD, "role_ids": [auditor_role["id"]]}).json()
    visible = admin.post("/api/users", json={"username": f"scope-visible-{uuid4()}", "display_name": "范围内用户",
                                               "password": PASSWORD}).json()
    hidden = admin.post("/api/users", json={"username": f"scope-hidden-{uuid4()}", "display_name": "范围外用户",
                                              "password": PASSWORD}).json()
    visible_id, hidden_id = str(uuid4()), str(uuid4())
    document_id, version, chunk = str(uuid4()), str(uuid4()), str(uuid4())
    identity_key = '["default","%s","%s","%s","1"]' % (document_id, version, chunk)
    retrieval = {"status": "complete", "routes": [{"route_id": "documents-vector", "method": "vector",
        "status": "success", "candidates": [{"identity": identity_key, "document_id": document_id,
        "document_version": version, "chunk_id": chunk, "chunk_version": "1"}]}],
        "candidates": [{"identity": identity_key, "document_id": document_id, "document_version": version,
        "chunk_id": chunk, "chunk_version": "1"}]}
    add_turn(settings, visible["id"], request_id=visible_id, question="可见提问", retrieval=retrieval)
    add_turn(settings, hidden["id"], request_id=hidden_id, question="范围外敏感提问", retrieval=retrieval)
    grant = admin.put(f"/api/users/{auditor['id']}/operation-scope",
                      json={"user_ids": [visible["id"]], "department_ids": [], "revision": 0})
    assert grant.status_code == 200, grant.text

    login = admin.post("/api/auth/login", json={"username": auditor["username"], "password": PASSWORD})
    assert login.status_code == 200, login.text
    admin.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
    listing = admin.get("/api/audits", params={"page_size": 1})
    assert listing.status_code == 200, listing.text
    assert listing.json()["total"] == 1
    assert [row["id"] for row in listing.json()["items"]] == [visible_id]
    detail = admin.get(f"/api/audits/{visible_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["routes"][0]["candidate_count"] == 0
    assert detail.json()["routes"][0]["status"] == "empty"
    assert detail.json()["authorized_candidates"] == []
    assert document_id not in detail.text
    assert admin.get(f"/api/audits/{hidden_id}").status_code == 404


# FAQ current-ACL audit projection is covered through real HTTP in test_faq_http.py.
