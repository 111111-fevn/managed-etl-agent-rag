"""Organization behavior through HTTP, backed by a dedicated real PostgreSQL DB."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from knowledge_platform.app import create_app
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import migrate

PASSWORD = "organization-http-password"


@pytest.fixture
def settings():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set TEST_DATABASE_URL to a disposable real PostgreSQL database")
    settings = Settings(database_url=dsn, jwt_secret="organization-http-test-signing-secret")
    migrate(settings)
    return settings


@pytest.fixture
def admin(settings):
    username = f"org-admin-{uuid4()}"
    bootstrap_admin(settings, username, PASSWORD, "组织管理员")
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
        yield client


def create(client, resource, **body):
    response = client.post(f"/api/{resource}", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def test_department_tree_rejects_cycles_concurrent_cycles_and_stale_changes(admin, settings):
    first = create(admin, "departments", name="财务")
    child = create(admin, "departments", name="核算", parent_id=first["id"])
    assert admin.put(f"/api/departments/{first['id']}", json={
        "name": "财务", "parent_id": first["id"], "revision": 1,
    }).status_code == 422
    assert admin.put(f"/api/departments/{first['id']}", json={
        "name": "财务", "parent_id": child["id"], "revision": 1,
    }).status_code == 422
    assert admin.delete(f"/api/departments/{first['id']}?revision=1").status_code == 409
    updated = admin.put(f"/api/departments/{child['id']}", json={
        "name": "财务核算", "parent_id": first["id"], "revision": 1,
    })
    assert updated.status_code == 200
    assert updated.json()["revision"] == 2
    assert admin.put(f"/api/departments/{child['id']}", json={
        "name": "过期覆盖", "parent_id": None, "revision": 1,
    }).status_code == 409
    roots = [create(admin, "departments", name=name) for name in ("并发甲", "并发乙")]
    barrier = Barrier(2)

    def reparent(index):
        barrier.wait()
        return admin.put(f"/api/departments/{roots[index]['id']}", json={
            "name": roots[index]["name"], "parent_id": roots[1-index]["id"], "revision": 1,
        }).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reparent, (0, 1))) == [200, 422]
    with TestClient(create_app(settings)) as restarted:
        response = restarted.get("/api/departments?tree=true", headers=dict(admin.headers))
        assert response.status_code == 200
        parent = next(item for item in response.json()["items"] if item["id"] == first["id"])
        assert parent["children"][0]["name"] == "财务核算"
    assert admin.delete(f"/api/departments/{child['id']}?revision=2").status_code == 204
    assert admin.delete(f"/api/departments/{first['id']}?revision=1").status_code == 204


def test_multi_role_capabilities_and_server_changes_apply_to_existing_token(admin, settings):
    viewer = create(admin, "roles", name=f"查看-{uuid4()}", permissions=["department:read", "knowledge:read"])
    creator = create(admin, "roles", name=f"创建-{uuid4()}", permissions=["department:create", "knowledge:import", "chat:use"])
    assert admin.post("/api/roles", json={"name": "无效能力", "permissions": ["*"]}).status_code == 422
    first = create(admin, "departments", name="业务部")
    second = create(admin, "departments", name="支持部")
    user = create(admin, "users", username=f"member-{uuid4()}", display_name="业务成员", password=PASSWORD,
                  department_id=first["id"], role_ids=[viewer["id"], creator["id"]])
    assert "password" not in user and "password_hash" not in user
    with TestClient(create_app(settings)) as member:
        login = member.post("/api/auth/login", json={"username": user["username"], "password": PASSWORD}).json()
        member.headers["Authorization"] = f"Bearer {login['access_token']}"
        identity = member.get("/api/auth/me").json()
        assert set(identity["role_ids"]) == {viewer["id"], creator["id"]}
        assert identity["permissions"] == ["chat:use", "department:create", "department:read", "knowledge:import", "knowledge:read"]
        assert member.get("/api/departments").status_code == 200
        created = create(member, "departments", name="获准创建")
        assert member.delete(f"/api/departments/{created['id']}?revision=1").status_code == 403
        assert member.get("/api/users", headers={"X-User-ID": login["user"]["id"], "X-Permissions": "user:read"}).status_code == 403
        assert member.post("/api/departments", json={"name": "伪造", "permissions": ["*"]}).status_code == 422
        assert admin.delete(f"/api/roles/{viewer['id']}?revision=1").status_code == 409
        assert admin.delete(f"/api/departments/{first['id']}?revision=1").status_code == 409
        changed_role = admin.put(f"/api/roles/{creator['id']}", json={"name": creator["name"], "permissions": ["chat:use"], "revision": 1})
        assert changed_role.status_code == 200
        assert member.post("/api/departments", json={"name": "已撤权"}).status_code == 403
        assert member.get("/api/auth/me").json()["authz_revision"] > login["user"]["authz_revision"]
        changed_user = admin.put(f"/api/users/{user['id']}", json={"department_id": second["id"], "revision": 1})
        assert changed_user.status_code == 200
        assert changed_user.json()["role_ids"] == user["role_ids"]
        identity = member.get("/api/auth/me").json()
        assert identity["department_id"] == second["id"]
        assert identity["authz_revision"] > login["user"]["authz_revision"]
        assert admin.put(f"/api/users/{user['id']}", json={"role_ids": [viewer["id"]], "revision": 2}).status_code == 200
        identity = member.get("/api/auth/me").json()
        assert identity["role_ids"] == [viewer["id"]]
        assert "chat:use" not in identity["permissions"]
        assert admin.put(f"/api/users/{user['id']}", json={"enabled": False, "revision": 3}).status_code == 200
        assert member.get("/api/auth/me").status_code == 401
        assert member.post("/api/auth/login", json={"username": user["username"], "password": PASSWORD}).status_code == 401


def test_user_edit_cannot_bypass_assignment_and_failed_changes_are_atomic(admin, settings):
    editor_role = create(admin, "roles", name=f"账号编辑-{uuid4()}", permissions=["user:read", "user:create", "user:update"])
    target_role = create(admin, "roles", name=f"AI使用-{uuid4()}", permissions=["chat:use"])
    editor = create(admin, "users", username=f"editor-{uuid4()}", display_name="账号维护", password=PASSWORD,
                    role_ids=[editor_role["id"]])
    target = create(admin, "users", username=f"target-{uuid4()}", display_name="待维护", password=PASSWORD,
                    role_ids=[target_role["id"]])
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/auth/login", json={"username": editor["username"], "password": PASSWORD}).json()
        client.headers["Authorization"] = f"Bearer {login['access_token']}"
        result = client.put(f"/api/users/{target['id']}", json={"display_name": "已维护", "revision": 1})
        assert result.status_code == 200
        assert result.json()["role_ids"] == [target_role["id"]]
        assert client.put(f"/api/users/{target['id']}", json={"role_ids": [editor_role["id"]], "revision": 2}).status_code == 403
        assert client.post("/api/users", json={"username": f"forbidden-{uuid4()}", "display_name": "不能授权", "password": PASSWORD,
                                                "role_ids": [target_role["id"]]}).status_code == 403
    # An invalid role rolls back the earlier role removal and leaves profile/version unchanged.
    assert admin.put(f"/api/users/{target['id']}", json={"display_name": "不得残留", "role_ids": [str(uuid4())], "revision": 2}).status_code == 409
    response = admin.get("/api/users", params={"q": target["username"]}).json()
    assert response["total"] == 1
    assert response["items"][0]["display_name"] == "已维护"
    assert response["items"][0]["revision"] == 2
    assert response["items"][0]["role_ids"] == [target_role["id"]]
    assert admin.put(f"/api/users/{target['id']}", json={"display_name": "过期", "revision": 1}).status_code == 409
    audits = admin.get("/api/organization/audits", params={"entity_id": target["id"]})
    assert audits.status_code == 200
    assert audits.json()["total"] == 2  # create + successful edit only


def test_capability_tree_and_audited_lifecycle_survive_restart(admin, settings):
    tree = admin.get("/api/capabilities")
    assert tree.status_code == 200
    knowledge = next(item for item in tree.json()["items"] if item["id"] == "knowledge")
    assert {item["id"] for item in knowledge["children"]} == {
        "knowledge:read", "knowledge:create", "knowledge:import", "knowledge:update", "knowledge:delete", "knowledge:acl", "knowledge:assign",
    }
    role = create(admin, "roles", name=f"独立组织管理-{uuid4()}", permissions=["department:read", "audit:read"])
    assert admin.put(f"/api/roles/{role['id']}", json={"name": role["name"], "permissions": ["department:read"], "revision": 1}).status_code == 200
    assert admin.delete(f"/api/roles/{role['id']}?revision=1").status_code == 409
    assert admin.delete(f"/api/roles/{role['id']}?revision=2").status_code == 204
    user = create(admin, "users", username=f"deleted-{uuid4()}", display_name="删除账号", password=PASSWORD)
    login = admin.post("/api/auth/login", json={"username": user["username"], "password": PASSWORD}).json()
    assert login["user"]["permissions"] == []
    assert admin.delete(f"/api/users/{user['id']}?revision=1").status_code == 204
    with TestClient(create_app(settings)) as restarted:
        response = restarted.get("/api/organization/audits", params={"entity_id": role["id"]}, headers=dict(admin.headers))
        assert response.status_code == 200
        items = response.json()["items"]
        assert response.json()["total"] == 3
        assert {item["action"] for item in items} == {"create", "update", "delete"}
        edited = next(item for item in items if item["action"] == "update")
        assert edited["before_data"]["permissions"] == ["audit:read", "department:read"]
        assert edited["after_data"]["permissions"] == ["department:read"]
        assert edited["actor_id"] == admin.get("/api/auth/me").json()["id"]
        assert edited["created_at"]
        deleted = restarted.get("/api/organization/audits", params={"entity_id": user["id"]}, headers=dict(admin.headers)).json()
        assert deleted["total"] == 2
        assert PASSWORD not in str(deleted) and "password_hash" not in str(deleted)
        assert restarted.get("/api/auth/me", headers={"Authorization": f"Bearer {login['access_token']}"}).status_code == 401
