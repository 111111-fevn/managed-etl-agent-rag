"""Public HTTP acceptance with real PostgreSQL; provider fixtures are not real models."""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from knowledge_platform.app import create_app
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import connect, migrate


@pytest.fixture
def settings():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set TEST_DATABASE_URL to a disposable PostgreSQL database")
    config = Settings(database_url=dsn, jwt_secret="model-http-test-signing-key-at-least-32-characters", _env_file=None,
                      model_endpoint_allowlist="http://127.0.0.1:18081/v1/embeddings,https://chat.example/v1/chat/completions")
    migrate(config)
    with connect(config) as db:
        db.execute("TRUNCATE model_settings_history, model_settings, model_effective_versions")
        db.execute("TRUNCATE knowledge_bases CASCADE")
        db.execute("INSERT INTO knowledge_bases(id) VALUES ('default')")
    return config


def login(client, settings):
    username = f"models-{uuid4()}"
    bootstrap_admin(settings, username, "model-http-password", "模型管理员")
    result = client.post("/api/auth/login", json={"username": username, "password": "model-http-password"})
    assert result.status_code == 200
    return {"Authorization": f"Bearer {result.json()['access_token']}"}


def test_settings_persist_with_explicit_secret_operations_and_revision(settings):
    with TestClient(create_app(settings)) as client:
        headers = login(client, settings)
        assert client.get("/api/settings").status_code == 401
        initial = client.get("/api/settings", headers=headers).json()
        assert initial["revision"] == 0
        assert len(initial["effective_version"]) == 64
        initial_versions = client.get("/api/settings/history", headers=headers).json()["effective_versions"]
        assert initial_versions[0]["version"] == initial["effective_version"]
        assert initial_versions[0]["database_revision"] == 0
        saved = client.put("/api/settings", headers=headers, json={
            "expected_revision": 0,
            "embedding": {"base_url": "http://127.0.0.1:18081/v1", "model": "bge-m3", "dimension": 1024,
                          "api_key": {"operation": "replace", "value": "never-echo-this-secret"}},
            "chat": {"base_url": "https://chat.example/v1", "model": "chat-model"},
        })
        assert saved.status_code == 200
        assert saved.json()["embedding"]["has_api_key"] is True
        assert "never-echo-this-secret" not in saved.text
        assert client.put("/api/settings", headers=headers, json={"expected_revision": 0}).status_code == 409
    with TestClient(create_app(settings)) as restarted:
        loaded = restarted.get("/api/settings", headers=headers).json()
        assert loaded["embedding"]["model"] == "bge-m3"
        assert loaded["chat"]["model"] == "chat-model"
        kept = restarted.put("/api/settings", headers=headers, json={
            "expected_revision": 1, "embedding": {"api_key": {"operation": "keep"}},
        })
        assert kept.json()["embedding"]["has_api_key"] is True
        cleared = restarted.put("/api/settings", headers=headers, json={
            "expected_revision": 2, "embedding": {"api_key": {"operation": "clear"}},
        })
        assert cleared.json()["embedding"]["has_api_key"] is False
        history = restarted.get("/api/settings/history", headers=headers)
        assert history.status_code == 200
        assert len(history.json()["items"]) == 3
        assert "never-echo-this-secret" not in history.text
        assert "api_key" not in history.text


def test_environment_locks_and_current_permissions(settings):
    locked = settings.model_copy(update={"embedding_model": "deployment-model"})
    with TestClient(create_app(settings)) as client:
        headers = login(client, settings)
        saved = client.put("/api/settings", headers=headers, json={
            "expected_revision": 0, "embedding": {"model": "database-model"},
        })
        assert saved.status_code == 200
    with TestClient(create_app(locked)) as client:
        visible = client.get("/api/settings", headers=headers).json()
        assert visible["embedding"]["model"] == "deployment-model"
        assert visible["embedding"]["sources"]["model"] == "env"
        refused = client.put("/api/settings", headers=headers, json={
            "expected_revision": 1, "embedding": {"model": "pretend-saved"},
        })
        assert refused.status_code == 409
        assert client.get("/api/settings", headers=headers).json()["revision"] == 1
        user_id = client.get("/api/auth/me", headers=headers).json()["id"]
        # Arrange an ordinary current identity until T02 supplies organization HTTP operations.
        with connect(settings) as db:
            db.execute("DELETE FROM user_roles WHERE user_id=%s", (user_id,))
        for method, path, body in [("GET", "/api/settings", None), ("GET", "/api/settings/history", None),
                                    ("PUT", "/api/settings", {"expected_revision": 1}),
                                    ("POST", "/api/settings/test", {"kind": "embedding"})]:
            assert client.request(method, path, headers=headers, json=body).status_code == 403


@pytest.fixture
def provider():
    """Local HTTP protocol fixture; no model inference occurs here."""
    state = {"status": 200, "dimension": 3, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append((self.path, body, self.headers.get("Authorization")))
            if state.get("delay"):
                time.sleep(state["delay"])
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if state.get("delay"):
                return
            if state.get("invalid"):
                self.wfile.write(b'{"invalid":"never-echo-this-secret"}')
            elif state["status"] != 200:
                self.wfile.write(b'{"error":"never-echo-this-secret"}')
            elif self.path.endswith("embeddings"):
                self.wfile.write(json.dumps({"model": "/model", "data": [
                    {"index": index, "embedding": [0.25] * state["dimension"]} for index in range(len(body["input"]))
                ]}).encode())
            else:
                if "chat_events" in state:
                    for event in state["chat_events"]:
                        self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
                    self.wfile.write(b'data: [DONE]\n\n')
                    return
                if state.get("partial"):
                    self.wfile.write(b'data: {"usage":{"prompt_tokens":11},"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}\n\n')
                    return
                self.wfile.write(b'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}\n\n')
                self.wfile.write('data: {"choices":[{"delta":{"content":"连接"},"finish_reason":null}]}\n\n'.encode())
                self.wfile.write('data: {"choices":[{"delta":{"content":"成功"},"finish_reason":null}]}\n\n'.encode())
                self.wfile.write(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["base_url"] = f"http://127.0.0.1:{server.server_port}/v1"
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


def configure_provider(settings, provider):
    base = provider["base_url"]
    return settings.model_copy(update={
        "model_endpoint_allowlist": f"{base}/embeddings,{base}/chat/completions",
    })


def save_provider(client, headers, provider):
    response = client.put("/api/settings", headers=headers, json={
        "expected_revision": 0,
        "embedding": {"base_url": provider["base_url"], "model": "fixture-embed", "dimension": 3,
                      "api_key": {"operation": "replace", "value": "never-echo-this-secret"}},
        "chat": {"base_url": provider["base_url"], "model": "fixture-chat"},
    })
    assert response.status_code == 200


def test_real_http_adapter_protocol_with_unknown_usage_and_model_alias(settings, provider):
    config = configure_provider(settings, provider)
    with TestClient(create_app(config)) as client:
        headers = login(client, config)
        save_provider(client, headers, provider)
        result = client.post("/api/settings/test", headers=headers, json={"kind": "embedding", "texts": ["第一条", "second"]})
        assert result.status_code == 200
        assert result.json()["dimension"] == 3
        assert result.json()["count"] == 2
        assert result.json()["receipt"]["input_tokens"] is None
        assert result.json()["receipt"]["usage_source"] == "unknown"
        assert result.json()["receipt"]["reported_model"] == "/model"
        assert provider["requests"][0][2] == "Bearer never-echo-this-secret"
        chat = client.post("/api/settings/test", headers=headers, json={"kind": "chat"})
        assert chat.status_code == 200
        assert chat.json()["receipt"]["output_tokens"] is None
        assert "never-echo-this-secret" not in chat.text
        from knowledge_platform.models import ModelError, ModelRuntime
        with connect(config) as db:
            runtime = ModelRuntime(db, config)
            dispatched = len(provider["requests"])
            with pytest.raises(ModelError, match="超时"):
                runtime.embed(["expired"], remaining=0)
            assert len(provider["requests"]) == dispatched
            events = list(runtime.stream_chat([{"role": "user", "content": "test"}], remaining=5))
        assert [event.delta for event in events if event.kind == "delta"] == ["连接", "成功"]
        assert events[-1].kind == "receipt"
        provider["partial"] = True
        with connect(config) as db:
            runtime = ModelRuntime(db, config)
            with pytest.raises(ModelError, match="提前结束"):
                list(runtime.stream_chat([{"role": "user", "content": "partial usage"}]))
            assert runtime.last_chat_receipt.outcome == "incomplete"
            assert runtime.last_chat_receipt.input_tokens == 11
            assert runtime.last_chat_receipt.output_tokens is None


@pytest.mark.parametrize("fault, expected_status, code", [
    ({"status": 401}, 503, "model_unauthorized"),
    ({"status": 429}, 503, "model_rate_limited"),
    ({"status": 413}, 413, "model_input_too_large"),
    ({"status": 302}, 503, "model_redirect_rejected"),
    ({"dimension": 4}, 503, "model_dimension_mismatch"),
    ({"invalid": True}, 503, "model_invalid_response"),
    ({"delay": 0.2}, 504, "model_timeout"),
])
def test_provider_failures_are_safe_and_never_retried(settings, provider, fault, expected_status, code):
    config = configure_provider(settings, provider).model_copy(update={"model_request_timeout": 0.05})
    with TestClient(create_app(config)) as client:
        headers = login(client, config)
        save_provider(client, headers, provider)
        provider.update(fault)
        response = client.post("/api/settings/test", headers=headers, json={"kind": "embedding"})
        assert response.status_code == expected_status
        assert response.json()["code"] == code
        assert response.json()["request_id"]
        assert "never-echo-this-secret" not in response.text
        assert len(provider["requests"]) == 1


def test_endpoint_allowlist_and_published_profiles_apply_to_save_and_runtime(settings, provider, monkeypatch):
    from knowledge_platform import models
    config = configure_provider(settings, provider)
    with TestClient(create_app(config)) as client:
        headers = login(client, config)
        forbidden = client.put("/api/settings", headers=headers, json={
            "expected_revision": 0, "embedding": {"base_url": "http://127.0.0.1:9/v1"},
        })
        assert forbidden.status_code == 422
        save_provider(client, headers, provider)
        with connect(config) as db:
            runtime = models.ModelRuntime(db, config)
            fingerprint = models.embedding_profile_fingerprint(runtime.profile())
            monkeypatch.setattr(models, "get_published_embedding_profiles", lambda _db: {fingerprint})
            db.execute("UPDATE knowledge_bases SET active_embedding_profile=%s::jsonb WHERE id='default'",
                       (json.dumps(runtime.profile()),))
            db.commit()
            changed = client.put("/api/settings", headers=headers, json={
                "expected_revision": 1, "embedding": {"model": "incompatible"},
            })
            assert changed.status_code == 409
            rotated = client.put("/api/settings", headers=headers, json={
                "expected_revision": 1, "embedding": {"api_key": {"operation": "replace", "value": "rotated-key"}},
            })
            assert rotated.status_code == 200
            runtime.embed(["retained profile"])
            assert provider["requests"][-1][2] == "Bearer never-echo-this-secret"
            assert runtime.revision == 1
            assert runtime.profile()["model"] == "fixture-embed"
    overridden = config.model_copy(update={"embedding_model": "incompatible-environment"})
    with TestClient(create_app(overridden)) as client:
        refused = client.post("/api/settings/test", headers=headers, json={"kind": "embedding"})
        assert refused.status_code == 409
    denied = config.model_copy(update={"model_endpoint_allowlist": ""})
    with TestClient(create_app(denied)) as client:
        refused = client.post("/api/settings/test", headers=headers, json={"kind": "embedding"})
        assert refused.status_code == 422
    unsafe_environment = config.model_copy(update={"embedding_base_url": "http://user:never-echo-this-secret@127.0.0.1/v1"})
    with TestClient(create_app(unsafe_environment)) as client:
        refused = client.get("/api/settings", headers=headers)
        assert refused.status_code == 422
        assert "never-echo-this-secret" not in refused.text
    assert len(provider["requests"]) == 1


def test_independent_timeouts_persist_lock_and_are_captured(settings, provider):
    from knowledge_platform.models import ModelRuntime
    config = configure_provider(settings, provider)
    with TestClient(create_app(config)) as client:
        headers = login(client, config)
        save_provider(client, headers, provider)
        changed = client.put("/api/settings", headers=headers, json={
            "expected_revision": 1, "embedding": {"timeout": 0.05}, "chat": {"timeout": 4},
        })
        assert changed.status_code == 200
    with TestClient(create_app(config)) as client, connect(config) as db:
        assert client.get("/api/settings", headers=headers).json()["embedding"]["timeout"] == 0.05
        captured = ModelRuntime(db, config)
        assert captured.profile("chat")["timeout"] == 4
        assert client.put("/api/settings", headers=headers, json={
            "expected_revision": 2, "embedding": {"timeout": 9},
        }).status_code == 200
        assert captured.profile()["timeout"] == 0.05
    locked = config.model_copy(update={"embedding_timeout": 0.05, "chat_timeout": 8})
    with TestClient(create_app(locked)) as client:
        visible = client.get("/api/settings", headers=headers).json()
        assert visible["embedding"]["timeout"] == 0.05
        assert visible["chat"]["timeout"] == 8
        assert visible["embedding"]["sources"]["timeout"] == "env"
        assert client.put("/api/settings", headers=headers, json={
            "expected_revision": 3, "chat": {"timeout": 5},
        }).status_code == 409
        provider["delay"] = 0.2
        result = client.post("/api/settings/test", headers=headers, json={"kind": "embedding"})
        assert result.status_code == 504
        assert result.json()["code"] == "model_timeout"
        assert len(provider["requests"]) == 1


def test_effective_versions_trace_environment_changes_without_secret_fingerprints(settings, provider):
    from knowledge_platform.models import ModelRuntime
    config = configure_provider(settings, provider)
    with TestClient(create_app(config)) as client:
        headers = login(client, config)
        save_provider(client, headers, provider)
        original = client.get("/api/settings", headers=headers).json()
        first = original["effective_version"]
        user = client.get("/api/auth/me", headers=headers).json()
    changed = config.model_copy(update={"embedding_model": "env-embed", "chat_model": "env-chat", "chat_timeout": 4})
    with TestClient(create_app(changed)) as client:
        visible = client.get("/api/settings", headers=headers).json()
        second = visible["effective_version"]
        assert second != first
        assert visible["revision"] == original["revision"] == 1
        with connect(changed) as db:
            db.execute("UPDATE users SET display_name='uncommitted caller' WHERE id=%s", (user["id"],))
            runtime = ModelRuntime(db, changed)
            assert runtime.revision == 1
            assert runtime.effective_version == second
            with connect(changed) as independent:
                assert independent.execute("SELECT display_name FROM users WHERE id=%s", (user["id"],)).fetchone()["display_name"] == user["display_name"]
                assert independent.execute("SELECT configuration FROM model_effective_versions WHERE version=%s", (second,)).fetchone()["configuration"]["chat"]["timeout"] == 4
            db.rollback()
            result = runtime.embed(["version receipt"])
            assert result.receipt.effective_version == second
        tested = client.post("/api/settings/test", headers=headers, json={"kind": "chat"})
        assert tested.json()["receipt"]["effective_version"] == second
        history = client.get("/api/settings/history", headers=headers)
        assert history.json()["items"][0]["effective_version"] == first
        versions = {entry["version"]: entry for entry in history.json()["effective_versions"]}
        assert versions[second]["configuration"]["embedding"]["model"] == "env-embed"
        assert versions[second]["configuration"]["chat"]["model"] == "env-chat"
        assert "api_key" not in history.text
        assert "never-echo-this-secret" not in history.text
    secret_only = changed.model_copy(update={"chat_api_key": SecretStr("secret-rotation-only")})
    with TestClient(create_app(secret_only)) as client:
        assert client.get("/api/settings", headers=headers).json()["effective_version"] == second
    with TestClient(create_app(config)) as client:
        assert client.get("/api/settings", headers=headers).json()["effective_version"] == first
        rotated = client.put("/api/settings", headers=headers, json={
            "expected_revision": 1, "embedding": {"api_key": {"operation": "replace", "value": "new-version-secret"}},
        })
        assert rotated.json()["revision"] == 2
        assert rotated.json()["effective_version"] == first
        assert client.put("/api/settings", headers=headers, json={"expected_revision": 1}).status_code == 409
        assert second in {entry["version"] for entry in client.get("/api/settings/history", headers=headers).json()["effective_versions"]}


@pytest.mark.parametrize("event", [
    {"choices": [{"delta": {}, "finish_reason": {"bad": "private-invalid-value"}}]},
    {"choices": [{"delta": {}, "finish_reason": "not-an-openai-reason"}]},
    {"choices": {"0": {"delta": {}, "finish_reason": "stop"}}},
])
def test_invalid_chat_completion_never_becomes_a_success_receipt(settings, provider, event):
    from dataclasses import asdict
    from knowledge_platform.models import ModelError, ModelRuntime
    config = configure_provider(settings, provider)
    provider["chat_events"] = [event]
    with TestClient(create_app(config)) as client:
        headers = login(client, config)
        save_provider(client, headers, provider)
        response = client.post("/api/settings/test", headers=headers, json={"kind": "chat"})
        assert response.status_code == 503
        assert response.json()["code"] == "model_invalid_response"
        assert "private-invalid-value" not in response.text
        with connect(config) as db:
            runtime = ModelRuntime(db, config)
            with pytest.raises(ModelError, match="格式不合法"):
                list(runtime.stream_chat([{"role": "user", "content": "protocol fixture"}]))
            receipt = runtime.last_chat_receipt
            assert receipt.outcome == "incomplete"
            assert receipt.finish_reason is None
            assert "private-invalid-value" not in json.dumps(asdict(receipt))


@pytest.mark.parametrize("allowed_kind", ["embedding", "chat"])
def test_runtime_endpoint_permission_is_independent_for_each_kind(settings, provider, allowed_kind):
    path = "embeddings" if allowed_kind == "embedding" else "chat/completions"
    config = settings.model_copy(update={
        "embedding_base_url": provider["base_url"], "embedding_model": "fixture-embed", "embedding_dimension": 3,
        "chat_base_url": provider["base_url"], "chat_model": "fixture-chat",
        "model_endpoint_allowlist": f"{provider['base_url']}/{path}",
    })
    with TestClient(create_app(config)) as client:
        headers = login(client, config)
        allowed = client.post("/api/settings/test", headers=headers, json={"kind": allowed_kind})
        assert allowed.status_code == 200
        denied_kind = "chat" if allowed_kind == "embedding" else "embedding"
        denied = client.post("/api/settings/test", headers=headers, json={"kind": denied_kind})
        assert denied.status_code == 422
        assert denied.json()["code"] == "model_configuration_rejected"
        assert len(provider["requests"]) == 1
        assert provider["requests"][0][0].endswith(path)


def test_connection_without_configuration_returns_actionable_safe_error(settings):
    with TestClient(create_app(settings)) as client:
        headers = login(client, settings)
        failed = client.post("/api/settings/test", headers=headers, json={"kind": "embedding"})
        assert failed.status_code == 503
        assert failed.json()["code"] == "model_not_configured"
        assert "配置" in failed.json()["detail"]
