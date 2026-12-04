"""Current four-dimensional authorization through the same public HTTP boundary."""
from uuid import uuid4

from fastapi.testclient import TestClient

from knowledge_platform.app import create_app
from knowledge_platform.knowledge.worker import ImportWorker
from test_knowledge_http import settings, admin, upload, PASSWORD


def create(client, resource, **body):
    result = client.post(f"/api/{resource}", json=body)
    assert result.status_code == 201, result.text
    return result.json()


def member(admin, settings, permissions, *, department=None, extra_roles=()):
    role = create(admin, "roles", name=f"reader-{uuid4()}", permissions=permissions)
    user = create(admin, "users", username=f"reader-{uuid4()}", display_name=f"目录成员-{uuid4()}",
                  password=PASSWORD, department_id=department, role_ids=[role["id"], *extra_roles])
    client = TestClient(create_app(settings))
    login = client.post("/api/auth/login", json={"username": user["username"], "password": PASSWORD})
    client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
    return client, user


def test_four_dimensions_current_identity_and_governance_never_imply_read(admin, settings):
    parent = create(admin, "departments", name=f"财务-{uuid4()}")
    child = create(admin, "departments", name="财务子部门", parent_id=parent["id"])
    grant_role = create(admin, "roles", name=f"专项-{uuid4()}", permissions=[])
    dept_reader, dept_user = member(admin, settings, ["knowledge:read"], department=parent["id"])
    child_reader, _ = member(admin, settings, ["knowledge:read"], department=child["id"])
    role_reader, role_user = member(admin, settings, ["knowledge:read"], extra_roles=[grant_role["id"]])
    personal_reader, personal_user = member(admin, settings, ["knowledge:read"])
    governor, governor_user = member(admin, settings, ["knowledge:acl"])
    readers = [dept_reader, child_reader, role_reader, personal_reader]
    task = upload(admin, "受限七天退款说明。", "secret-payroll.txt").json()["items"][0]
    assert ImportWorker(settings).run_once(task_id=task["id"])
    doc_id = task["document_id"]
    row = next(r for r in admin.get("/api/documents?view=manage").json()["items"] if r["id"] == doc_id)
    assigned = admin.put(f"/api/documents/{doc_id}/managers", json={"revision": row["revision"], "manager_ids": [admin.get('/api/auth/me').json()['id'], governor_user['id']]})
    assert assigned.status_code == 200
    revision = assigned.json()["revision"]
    managed = governor.get("/api/documents?view=manage").json()["items"][0]
    assert managed["title"] is None and not managed["can_read"]
    assert governor.get("/api/documents?view=manage&q=secret-payroll").json()["total"] == 0
    assert governor.get(f"/api/tasks/{task['id']}").json()["filename"] is None
    assert admin.get(f"/api/tasks/{task['id']}").json()["filename"] == "secret-payroll.txt"
    assert governor.put(f"/api/documents/{doc_id}/managers", json={"revision": revision, "manager_ids": []}).status_code == 403
    directory = governor.get(f"/api/directory?purpose=knowledge_acl&document_id={doc_id}&q={personal_user['display_name']}")
    assert directory.status_code == 200
    assert directory.json()["users"] == [{"id": personal_user["id"], "name": personal_user["display_name"]}]
    assert governor.get("/api/users").status_code == 403
    assert personal_reader.get(f"/api/directory?purpose=knowledge_acl&document_id={doc_id}").status_code == 403
    combinations = [
        ({"global": True}, [True, True, True, True]),
        ({"department_ids": [parent["id"]]}, [True, False, False, False]),
        ({"role_ids": [grant_role["id"]]}, [False, False, True, False]),
        ({"user_ids": [personal_user["id"]]}, [False, False, False, True]),
        ({"department_ids": [parent["id"]], "role_ids": [grant_role["id"]]}, [True, False, True, False]),
        ({}, [False, False, False, False]),
    ]
    for acl, allowed in combinations:
        result = governor.put(f"/api/documents/{doc_id}/acl", json={"revision": revision, **acl})
        assert result.status_code == 200, result.text
        revision = result.json()["revision"]
        for reader, can_read in zip(readers, allowed):
            listed = reader.get(f"/api/documents?q={doc_id}&page_size=1").json()
            assert listed["total"] == int(can_read)
            assert len(listed["items"]) == int(can_read)
            for suffix in ("", "/chunks", "/download"):
                response = reader.get(f"/api/documents/{doc_id}{suffix}")
                assert response.status_code == (200 if can_read else 404), response.text
    # Missing and denied share the public code/detail, regardless of forged identity headers.
    denied = dept_reader.get(f"/api/documents/{doc_id}", headers={"X-Permissions": "knowledge:read", "X-User-ID": personal_user['id']}).json()
    missing = dept_reader.get(f"/api/documents/{uuid4()}").json()
    assert (denied['code'], denied['detail']) == (missing['code'], missing['detail'])
    result = governor.put(f"/api/documents/{doc_id}/acl", json={"revision": revision, "department_ids": [parent['id']]})
    assert result.status_code == 200
    assert dept_reader.get(f"/api/documents/{doc_id}").status_code == 200
    assert admin.put(f"/api/users/{dept_user['id']}", json={"revision": dept_user['revision'], "department_id": child['id']}).status_code == 200
    assert dept_reader.get(f"/api/documents/{doc_id}").status_code == 404
    # No role membership or capability is recovered from the still-valid old JWT.
    assert admin.put(f"/api/users/{role_user['id']}", json={"revision": role_user['revision'], "role_ids": []}).status_code == 200
    assert role_reader.get(f"/api/documents/{doc_id}").status_code == 403
    for client in [*readers, governor]:
        client.close()


def test_text_creation_is_independently_gated_and_audited_revisions_are_atomic(admin, settings):
    creator, _ = member(admin, settings, ["knowledge:create", "knowledge:acl", "audit:read"])
    key = str(uuid4())
    body = {"title": "文本知识", "category": "退款", "content": "七天内申请退款。"}
    headers = {"Idempotency-Key": key}
    result = creator.post("/api/documents", json=body, headers=headers)
    assert result.status_code == 202, result.text
    task = result.json()['items'][0]
    assert creator.post("/api/documents", json=body, headers=headers).json()['items'][0]['id'] == task['id']
    assert creator.post("/api/documents", json={**body, "content": "不同内容"}, headers=headers).status_code == 409
    assert upload(creator, "无上传能力").status_code == 403
    assert ImportWorker(settings).run_once(task_id=task['id'])
    doc_id = task['document_id']
    row = creator.get('/api/documents?view=manage').json()['items'][0]
    assert row['title'] is None
    changed = creator.put(f'/api/documents/{doc_id}/acl', json={"revision": row['revision'], "global": True})
    assert changed.status_code == 200
    assert creator.get(f'/api/documents/{doc_id}').status_code == 403
    assert creator.put(f'/api/documents/{doc_id}/acl', json={"revision": row['revision'], "global": False}).status_code == 409
    audit = creator.get(f'/api/documents/{doc_id}/audits').json()
    assert audit['total'] == 1
    assert audit['items'][0]['before_data']['global'] is False
    assert audit['items'][0]['after_data']['global'] is True
    assert 'content' not in audit['items'][0]['after_data']
    assert upload(admin, 'x' * (settings.knowledge_upload_bytes+1)).status_code == 413
    assert admin.post('/api/documents/import', files={'files': ('old.doc', b'old', 'application/msword')}, headers={'Idempotency-Key':str(uuid4())}).status_code == 422
    # User-form selectors use assignment/update capabilities, not organization read.
    editor, _ = member(admin, settings, ['user:update', 'user:assign'])
    assert editor.get('/api/roles').status_code == 403
    assert editor.get('/api/departments').status_code == 403
    assert editor.get('/api/directory?purpose=user_roles').status_code == 200
    assert editor.get('/api/directory?purpose=user_department').status_code == 200
    assert creator.get('/api/directory?purpose=user_roles').status_code == 403
    creator.close(); editor.close()
