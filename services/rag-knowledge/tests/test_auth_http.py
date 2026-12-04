"""HTTP acceptance against a disposable real PostgreSQL database, never SQLite."""
import os
from uuid import uuid4

import jwt
import pytest
from datetime import datetime, timedelta, timezone

from knowledge_platform.db import connect
from fastapi.testclient import TestClient

from knowledge_platform.app import create_app
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import migrate


@pytest.fixture
def settings():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set TEST_DATABASE_URL to a disposable real PostgreSQL database")
    settings = Settings(database_url=dsn, jwt_secret="http-test-secret-with-at-least-32-characters")
    migrate(settings)
    return settings


def test_login_survives_restart_and_logout_revokes_old_token(settings):
    username = f"admin-{uuid4()}"
    bootstrap_admin(settings, username, "http-test-password", "测试管理员")
    # Repeating bootstrap must not reset the existing account's password.
    bootstrap_admin(settings, username, "different-password", "测试管理员")
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/auth/me").status_code == 401
        failed = client.post("/api/auth/login", json={"username": username, "password": "wrong"})
        assert failed.status_code == 401
        missing = client.post("/api/auth/login", json={"username": "missing", "password": "wrong"})
        assert missing.json()["detail"] == failed.json()["detail"]
        login = client.post("/api/auth/login", json={"username": username, "password": "http-test-password"})
        assert login.status_code == 200
        data = login.json()
        assert data["token_type"] == "bearer"
        assert data["user"]["username"] == username
        assert "knowledge:acl" in data["user"]["permissions"]
        assert "*" not in data["user"]["permissions"]
        assert "password_hash" not in data["user"]
        headers = {"Authorization": f"Bearer {data['access_token']}"}
    with TestClient(create_app(settings)) as restarted:
        me = restarted.get("/api/auth/me", headers=headers)
        assert me.status_code == 200
        assert me.json() == data["user"]
        assert restarted.post("/api/auth/logout", headers=headers).status_code == 204
        assert restarted.get("/api/auth/me", headers=headers).status_code == 401
        assert restarted.get("/api/auth/me", headers={"Authorization": "Bearer broken"}).status_code == 401


def test_expired_signed_token_cannot_access_identity(settings):
    username = f"expired-{uuid4()}"
    bootstrap_admin(settings, username, "http-test-password", "过期会话")
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/auth/login", json={"username": username, "password": "http-test-password"})
        token = login.json()["access_token"]
        claims = jwt.decode(token, settings.jwt_secret.get_secret_value(), algorithms=["HS256"], issuer=settings.jwt_issuer)
        claims["exp"] = datetime.now(timezone.utc) - timedelta(seconds=10)
        expired = jwt.encode(claims, settings.jwt_secret.get_secret_value(), algorithm="HS256")
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {expired}"}).status_code == 401


def test_account_disabled_on_server_invalidates_existing_session(settings):
    username = f"disabled-{uuid4()}"
    bootstrap_admin(settings, username, "http-test-password", "停用账号")
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/auth/login", json={"username": username, "password": "http-test-password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        # Arrange a server-side account change; organization APIs are delivered in T02.
        with connect(settings) as db:
            db.execute("UPDATE users SET enabled=false,authz_revision=authz_revision+1 WHERE username=%s", (username,))
        assert client.get("/api/auth/me", headers=headers).status_code == 401
