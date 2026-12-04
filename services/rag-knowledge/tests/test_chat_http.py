"""Vertical HTTP verification for the authorized single-turn chat.

Groups: the real main chain, authorization and current-change revalidation, retrieval
quality and fault isolation, and idempotency plus disconnect handling. The embedding
model is the real BGE-M3 endpoint; the chat endpoint is the local protocol fixture in
``chat_protocol.py``, so streaming behaviour, receipts and failure paths are proven here
while real chat answer quality remains an explicit open item.
"""
from __future__ import annotations

import json
import os
from typing import Any
from concurrent.futures import ThreadPoolExecutor
from threading import Thread
from time import monotonic, sleep
import socket
import httpx
import uvicorn
from uuid import uuid4
from psycopg import sql

import pytest
from fastapi.testclient import TestClient

from knowledge_platform.app import create_app
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import connect, migrate
from knowledge_platform.knowledge.worker import ImportWorker

from chat_protocol import ChatProtocolServer

PASSWORD = "t04-http-password-2026"
QUESTION = "AX-100 何时清洁"
UNANSWERABLE = "保修费用是多少"
FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "chat-knowledge.txt")
FIXTURE = os.path.abspath(FIXTURE)


@pytest.fixture(scope="session")
def chat_server():
    with ChatProtocolServer() as server:
        yield server


@pytest.fixture(scope="session")
def settings(chat_server):
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set TEST_DATABASE_URL to a disposable PostgreSQL database")
    from psycopg.conninfo import conninfo_to_dict
    assert conninfo_to_dict(dsn)['dbname'] in {'knowledge_t05_test', 'knowledge_integration_test', 'knowledge_review_test'}
    return Settings(
        database_url=dsn, jwt_secret="t04-http-jwt-secret-long-enough-2026", _env_file=None,
        embedding_base_url="http://127.0.0.1:18081/v1", embedding_model="bge-m3", embedding_dimension=1024,
        chat_base_url=chat_server.base_url, chat_model="chat-protocol-fixture",
        model_endpoint_allowlist=f"http://127.0.0.1:18081/v1/embeddings,{chat_server.endpoint}",
        knowledge_tokenizer_path=os.environ["KNOWLEDGE_TOKENIZER_PATH"],
    )


@pytest.fixture(scope="session")
def database(settings):
    migrate(settings)
    with connect(settings) as db:
        db.execute("TRUNCATE chat_turns, chat_conversations, chat_used_evidence, chat_citations, "
                   "chat_model_calls, chat_terminal_events, knowledge_bases CASCADE")
        db.execute("INSERT INTO knowledge_bases(id) VALUES ('default')")
        db.commit()
    yield settings


@pytest.fixture(autouse=True)
def clean(database, chat_server):
    from psycopg.conninfo import conninfo_to_dict
    assert conninfo_to_dict(database.database_url)['dbname'] in {'knowledge_t05_test', 'knowledge_integration_test', 'knowledge_review_test'}
    with connect(database) as db:
        db.execute("TRUNCATE chat_turns, chat_conversations, chat_used_evidence, chat_citations, "
                   "chat_model_calls, chat_terminal_events, knowledge_bases CASCADE")
        db.execute("INSERT INTO knowledge_bases(id) VALUES ('default')")
    chat_server.state.scenario = "ok"
    chat_server.state.on_chunk = None


@pytest.fixture()
def admin(database):
    username = f"chat-admin-{uuid4()}"
    bootstrap_admin(database, username, PASSWORD, "问答管理员")
    client = TestClient(create_app(database))
    token = client.post("/api/auth/login", json={"username": username, "password": PASSWORD}).json()["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture()
def member(database, admin):
    def build(permissions, *, department=None, roles=()):
        role_id = None
        if permissions:
            role_id = create(admin, "roles", name=f"chat-role-{uuid4()}", permissions=list(permissions))["id"]
        user = create(admin, "users", username=f"chat-user-{uuid4()}", display_name="问答用户",
                      password=PASSWORD, department_id=department,
                      role_ids=([role_id] if role_id else []) + list(roles))
        client = TestClient(create_app(database))
        token = client.post("/api/auth/login",
                            json={"username": user["username"], "password": PASSWORD}).json()["access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        return client, user

    return build


def create(client, resource, **body) -> dict[str, Any]:
    response = client.post(f"/api/{resource}", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def import_document(admin, acl='{"global": true}', name="verification.txt") -> str:
    with open(FIXTURE, encoding="utf-8") as handle:
        text = handle.read()
    response = admin.post("/api/documents/import", headers={"Idempotency-Key": str(uuid4())},
                          files={"files": (name, text.encode(), "text/plain")}, data={"acl": acl})
    assert response.status_code == 202, response.text
    task = response.json()["items"][0]
    ImportWorker(admin.app.state.settings).run_once(task_id=task["id"])
    return task["document_id"]


def ask(client, question=QUESTION, *, key=None, conversation_id=None, client_request_id=None) -> Any:
    response = client.post("/api/chat", headers={"Idempotency-Key": key or str(uuid4())},
                           json={"question": question, "client_request_id": client_request_id or str(uuid4()),
                                 "conversation_id": conversation_id})
    return response


def events(response) -> list[tuple[str, dict]]:
    """Split an SSE body into (event, payload) pairs."""
    parsed = []
    for block in response.text.split("\n\n"):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        name, data = "message", {}
        for line in lines:
            if line.startswith("event:"):
                name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data = json.loads(line[len("data:"):].strip())
        parsed.append((name, data))
    return parsed


def rows(dsn, sql, parameters=()):
    with connect(Settings(database_url=dsn, jwt_secret="t04-http-jwt-secret-long-enough-2026", _env_file=None)) as db:
        return db.execute(sql, parameters).fetchall()


def turn_rows(database):
    return rows(database.database_url, "SELECT * FROM chat_turns ORDER BY accepted_at")


# --------------------------------------------------------------------------- main chain


def test_authorized_turn_streams_answer_with_typed_evidence(database, admin, chat_server):
    chat_server.state.scenario = "ok"
    document_id = import_document(admin)
    response = ask(admin)
    assert response.status_code == 200, response.text
    stream = events(response)
    names = [name for name, _ in stream]
    assert names[0] == "meta"
    assert names.count("done") == 1 and names[-1] == "done"
    assert "error" not in names
    meta = stream[0][1]
    assert meta["path"] == "retrieval" and meta["conversation_id"] and meta["message_id"]
    assert meta["client_request_id"] and meta["request_id"]
    answer = "".join(payload.get("content", "") for name, payload in stream if name == "delta")
    assert "500" in answer
    citations = next(payload for name, payload in stream if name == "citations")["items"]
    assert citations and all(item["document_version"] for item in citations)
    assert all(item["chunk_id"] != item["id"] for item in citations)
    done = stream[-1][1]
    assert done["status"] == "completed" and done["evidence_status"] == "used"
    assert done["faq_direct_hit"] is False
    assert done["latency"]["retrieval_ms"] > 0
    assert done["usage"]["embedding"]["usage_source"] == "provider"

    turn = turn_rows(database)[-1]
    assert turn["state"] == "completed" and turn["result_status"] == "completed"
    audit = turn["retrieval"]
    assert audit["status"] == "complete" and audit["snapshot_id"]
    methods = {route["method"]: route["status"] for route in audit["routes"]}
    assert methods == {"vector": "success", "bm25": "success"}
    assert all(candidate["fused_score"] for candidate in audit["candidates"])
    used = rows(database.database_url, "SELECT * FROM chat_used_evidence WHERE message_id=%s", (turn["message_id"],))
    assert used and all(entry["document_id"] == document_id for entry in used)
    assert all(entry["snapshot_id"] for entry in used)
    calls = rows(database.database_url, "SELECT * FROM chat_model_calls WHERE request_id=%s ORDER BY created_at",
                 (turn["request_id"],))
    assert sorted(call["kind"] for call in calls) == ["chat", "embedding"]
    assert calls[0]["usage_source"] == "provider" and calls[0]["input_tokens"]
    assert calls[1]["finish_reason"] == "stop"
    terminal = rows(database.database_url, "SELECT * FROM chat_terminal_events WHERE request_id=%s",
                    (turn["request_id"],))
    assert len(terminal) == 1 and terminal[0]["outcome"] == "completed"


def test_transient_terminal_failure_retries_the_same_result_and_complete_audit(database, admin, chat_server):
    import_document(admin)
    with connect(database) as db:
        db.execute('CREATE SEQUENCE review_terminal_attempts')
        db.execute("CREATE FUNCTION review_fail_first_terminal() RETURNS trigger LANGUAGE plpgsql AS $$ "
                   "BEGIN IF nextval('review_terminal_attempts')=1 THEN RAISE EXCEPTION 'review transient fault'; "
                   "END IF; RETURN NEW; END $$")
        db.execute('CREATE TRIGGER review_terminal_fault BEFORE INSERT ON chat_terminal_events '
                   'FOR EACH ROW EXECUTE FUNCTION review_fail_first_terminal()')
    try:
        key, client_id = str(uuid4()), str(uuid4())
        before = chat_server.state.calls()
        stream = events(ask(admin, key=key, client_request_id=client_id))
        assert [name for name, _ in stream][-2:] == ['citations', 'done']
        assert sum(name in ('error', 'done') for name, _ in stream) == 1
        assert chat_server.state.calls() == before + 1
        turn = turn_rows(database)[-1]
        assert turn['state'] == 'completed' and turn['retrieval']['status'] == 'complete'
        assert turn['evaluation']['sufficient'] is True and turn['authz_snapshot']
        assert turn['usage']['chat']['usage_source'] == 'provider'
        assert turn['latency']['total_ms'] is not None
        terminal = rows(database.database_url, 'SELECT * FROM chat_terminal_events WHERE request_id=%s', (turn['request_id'],))
        assert len(terminal) == 1
        assert terminal[0]['payload'] == stream[-1][1]
        assert terminal[0]['final_answer'] == ''.join(payload['content'] for name, payload in stream if name == 'delta')
        replay = events(ask(admin, key=key, client_request_id=client_id))
        assert [name for name, _ in replay] == ['meta', 'delta', 'citations', 'done']
        assert replay[-1][1] == stream[-1][1] and chat_server.state.calls() == before + 1
        assert len(rows(database.database_url, 'SELECT * FROM chat_model_calls WHERE request_id=%s', (turn['request_id'],))) == 2
    finally:
        with connect(database) as db:
            db.execute('DROP TRIGGER review_terminal_fault ON chat_terminal_events')
            db.execute('DROP FUNCTION review_fail_first_terminal()')
            db.execute('DROP SEQUENCE review_terminal_attempts')


def test_lost_terminal_commit_ack_recognizes_only_the_original_committed_result(database, admin, chat_server, monkeypatch):
    from contextlib import contextmanager
    from psycopg import OperationalError
    from knowledge_platform.chat import service

    import_document(admin)
    lost_ack = []

    class ConnectionBoundary:
        def __init__(self, connection):
            self.connection = connection
            self.terminal_write = False

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def execute(self, statement, *args, **kwargs):
            if isinstance(statement, str) and statement.startswith('INSERT INTO chat_terminal_events'):
                self.terminal_write = True
            return self.connection.execute(statement, *args, **kwargs)

        @contextmanager
        def transaction(self):
            with self.connection.transaction():
                yield
            if self.terminal_write and not lost_ack:
                lost_ack.append(True)
                raise OperationalError('injected commit acknowledgement loss after real PG commit')

    monkeypatch.setattr(service, 'connect', lambda settings: ConnectionBoundary(connect(settings)))
    before = chat_server.state.calls()
    stream = events(ask(admin))
    assert lost_ack == [True]
    assert [name for name, _ in stream][-2:] == ['citations', 'done']
    assert sum(name in ('done', 'error') for name, _ in stream) == 1
    assert chat_server.state.calls() == before + 1
    turn = turn_rows(database)[-1]
    terminal = rows(database.database_url, 'SELECT * FROM chat_terminal_events WHERE request_id=%s', (turn['request_id'],))
    assert turn['state'] == 'completed' and turn['evaluation']['sufficient'] and turn['authz_snapshot']
    assert len(terminal) == 1 and terminal[0]['payload'] == stream[-1][1]


def test_terminal_persistence_failure_never_emits_done(database, admin):
    import_document(admin)
    with connect(database) as db:
        db.execute('CREATE SEQUENCE review_persistent_terminal_attempts')
        db.execute("CREATE FUNCTION t05_fail_terminal() RETURNS trigger LANGUAGE plpgsql AS $$ "
                   "BEGIN PERFORM nextval('review_persistent_terminal_attempts'); "
                   "RAISE EXCEPTION 't05 terminal fault'; END $$")
        db.execute("CREATE TRIGGER t05_terminal_fault BEFORE INSERT ON chat_terminal_events "
                   "FOR EACH ROW EXECUTE FUNCTION t05_fail_terminal()")
    try:
        parsed = events(ask(admin))
        names = [name for name, _ in parsed]
        assert names.count('meta') == 1 and names.count('error') == 1 and 'done' not in names
        turn = turn_rows(database)[-1]
        assert turn['state'] == 'running'
        assert not rows(database.database_url, 'SELECT * FROM chat_terminal_events')
        assert rows(database.database_url, 'SELECT last_value FROM review_persistent_terminal_attempts')[0]['last_value'] == 3
    finally:
        with connect(database) as db:
            db.execute('DROP TRIGGER t05_terminal_fault ON chat_terminal_events')
            db.execute('DROP FUNCTION t05_fail_terminal()')
            db.execute('DROP SEQUENCE review_persistent_terminal_attempts')


def test_unanswerable_question_is_a_completed_insufficient_turn(database, admin):
    import_document(admin)
    response = ask(admin, UNANSWERABLE)
    assert response.status_code == 200, response.text
    stream = events(response)
    names = [name for name, _ in stream]
    assert names == ["meta", "delta", "done"]
    answer = stream[1][1]["content"]
    assert "不足以回答" in answer
    assert "保修" not in answer
    assert stream[-1][1]["evidence_status"] == "insufficient"
    turn = turn_rows(database)[-1]
    assert turn["state"] == "completed" and turn["evidence_status"] == "insufficient"
    assert turn["evaluation"]["sufficient"] is False
    assert turn["evaluation"]["reasons"]
    chat_calls = rows(database.database_url, "SELECT * FROM chat_model_calls WHERE kind='chat' AND request_id=%s",
                      (turn["request_id"],))
    assert chat_calls[0]["outcome"] == "no_call" and chat_calls[0]["input_tokens"] == 0
    assert chat_calls[0]["usage_source"] == "not_requested"


def test_chat_model_not_configured_fails_required_generation_without_collecting_gap(database, admin, monkeypatch):
    from knowledge_platform.models import ModelError, ModelRuntime

    import_document(admin)
    original = ModelRuntime.profile

    def profile(self, kind="embedding"):
        if kind == "chat":
            raise ModelError("model_not_configured", "请先配置模型地址、名称及 Embedding 维度")
        return original(self, kind)

    monkeypatch.setattr(ModelRuntime, "profile", profile)
    response = ask(admin, QUESTION)
    assert response.status_code == 200, response.text
    stream = events(response)
    assert [name for name, _ in stream] == ['meta', 'error']
    assert stream[0][1]['path'] == 'retrieval'
    assert stream[-1][1]['code'] == 'model_not_configured'
    turn = turn_rows(database)[-1]
    assert turn['evaluation']['sufficient'] and turn['retrieval']['status'] == 'complete'
    assert turn["state"] == "failed" and turn["failure_code"] == "model_not_configured"
    terminal = rows(database.database_url, 'SELECT * FROM chat_terminal_events WHERE request_id=%s', (turn['request_id'],))
    assert len(terminal) == 1 and terminal[0]['outcome'] == 'failed' and terminal[0]['final_answer'] is None
    assert not rows(database.database_url, 'SELECT 1 FROM knowledge_gap_occurrences WHERE request_id=%s', (turn['request_id'],))


def test_without_active_snapshot_retrieval_is_not_executed(database, admin):
    import_document(admin)
    with connect(database) as db:
        db.execute("UPDATE knowledge_bases SET active_snapshot_id=NULL")
        db.commit()
    try:
        response = ask(admin)
        assert response.status_code == 200, response.text
        stream = events(response)
        assert [name for name, _ in stream] == ["meta", "delta", "done"]
        assert "不足以回答" in stream[1][1]["content"]
        turn = turn_rows(database)[-1]
        assert turn["retrieval"]["status"] == "not_executed"
        assert turn["retrieval"]["reason"] == "no_active_snapshot"
        assert turn["evidence_status"] == "insufficient"
    finally:
        with connect(database) as db:
            db.execute("UPDATE knowledge_bases SET active_snapshot_id="
                       "(SELECT active_snapshot_id FROM knowledge_publish_operations "
                       "WHERE state='completed' LIMIT 1)")
            db.commit()


# --------------------------------------------------------------------------- authorization


def test_unauthorized_reader_only_sees_the_generic_notice(database, admin, member):
    import_document(admin)
    reader, _ = member(["chat:use", "knowledge:read"])
    with connect(database) as db:
        db.execute("UPDATE knowledge_documents SET acl_global=false")
    response = ask(reader, QUESTION)
    assert response.status_code == 200, response.text
    stream = events(response)
    assert [name for name, _ in stream] == ["meta", "delta", "done"]
    assert "不足以回答" in stream[1][1]["content"]
    assert "AX-100" not in response.text
    turn = turn_rows(database)[-1]
    assert turn["retrieval"]["candidates"] == []


def test_acl_grants_reach_the_model(database, admin, member):
    role = create(admin, "roles", name=f"chat-reader-{uuid4()}", permissions=["chat:use", "knowledge:read"])
    import_document(admin, acl=json.dumps({"role_ids": [role["id"]]}))
    reader, _ = member([], roles=[role["id"]])
    response = ask(reader, QUESTION)
    assert response.status_code == 200, response.text
    stream = events(response)
    assert "done" in [name for name, _ in stream]
    assert "500" in "".join(payload.get("content", "") for name, payload in stream if name == "delta")


@pytest.mark.parametrize("change", ["role", "session", "acl", "version"])
def test_mid_stream_revocation_stops_the_turn(database, admin, member, chat_server, change):
    chat_server.state.scenario = "slow"
    document_id = import_document(admin)
    reader, user = member(["chat:use", "knowledge:read"])

    def revoke():
        if change == "role":
            assert admin.put(f"/api/users/{user['id']}", json={"revision": user["revision"], "role_ids": []}).status_code == 200
        elif change == "session":
            assert reader.post("/api/auth/logout").status_code == 204
        elif change == "acl":
            document = admin.get(f"/api/documents/{document_id}").json()
            assert admin.put(f"/api/documents/{document_id}/acl",
                             json={"revision": document["revision"], "global": True}).status_code == 200
        else:
            with connect(database) as db:
                db.execute("UPDATE knowledge_documents SET published_version=NULL WHERE id=%s", (document_id,))
    chat_server.state.on_chunk = revoke
    response = ask(reader)
    parsed = events(response)
    names = [name for name, _ in parsed]
    assert names.count("meta") == 1 and names.count("error") == 1 and "done" not in names
    assert names[-1] == "error"
    assert parsed[-1][1]["code"] in ("forbidden", "unauthorized", "evidence_no_longer_authorized")
    turn = turn_rows(database)[-1]
    assert turn["state"] == "failed"
    terminal = rows(database.database_url, "SELECT * FROM chat_terminal_events WHERE request_id=%s", (turn["request_id"],))
    assert len(terminal) == 1 and terminal[0]["final_answer"] is None


def test_citation_requires_the_owner_and_a_live_document(database, admin, member):
    import_document(admin)
    response = ask(admin)
    assert response.status_code == 200
    citation = next(payload for name, payload in events(response) if name == "citations")["items"][0]
    other, _ = member(["chat:use"])
    assert other.get(f"/api/citations/{citation['id']}").status_code == 404
    assert admin.get(f"/api/citations/{citation['id']}").status_code == 200
    with connect(database) as db:
        db.execute("UPDATE knowledge_documents SET enabled=false, deleted_at=now()")
        db.commit()
    assert admin.get(f"/api/citations/{citation['id']}").status_code == 404


# --------------------------------------------------------------------------- faults


def test_vector_route_failure_is_a_technical_error(database, admin):
    import_document(admin)
    # Simulate a lost physical vector resource in this isolated database. BM25 remains usable;
    # a partial retrieval must still fail instead of becoming a business insufficiency answer.
    with connect(database) as db:
        original = db.execute("SELECT v.snapshot_id,v.resource_table FROM retrieval.vector_snapshots v "
                              "JOIN retrieval.publications p USING(knowledge_base_id,snapshot_id)").fetchall()
        assert len(original) == 1
        resource = sql.Identifier("retrieval", original[0]["resource_table"])
        db.execute(sql.SQL("ALTER TABLE {} RENAME COLUMN vector TO t05_fault_vector").format(resource))
    try:
        response = ask(admin)
    finally:
        with connect(database) as db:
            db.execute(sql.SQL("ALTER TABLE {} RENAME COLUMN t05_fault_vector TO vector").format(resource))
    assert response.status_code == 200, response.text
    parsed = events(response)
    assert [name for name, _ in parsed] == ["meta", "error"]
    assert parsed[-1][1]["code"] in ("retrieval_partial", "retrieval_route_failed", "retrieval_route_timeout")
    turn = turn_rows(database)[-1]
    assert turn["state"] == "failed" and turn["retrieval"]["status"] != "complete"
    assert not rows(database.database_url, "SELECT 1 FROM chat_model_calls WHERE kind='chat' AND request_id=%s",
                    (turn["request_id"],))


@pytest.mark.parametrize("scenario,code", [("rate_limited", "model_rate_limited"),
                                           ("length", "model_finish_length"),
                                           ("content_filter", "model_finish_content_filter")])
def test_chat_failures_end_the_turn_with_one_error(database, admin, chat_server, scenario, code):
    chat_server.state.scenario = scenario
    import_document(admin)
    response = ask(admin)
    assert response.status_code == 200, response.text
    parsed = events(response)
    names = [name for name, _ in parsed]
    assert "done" not in names and names[-1] == "error"
    assert parsed[-1][1]["code"] == code
    turn = turn_rows(database)[-1]
    assert turn["state"] == "failed" and turn["failure_code"] == code
    chat_call = rows(database.database_url, "SELECT * FROM chat_model_calls WHERE kind='chat' AND request_id=%s",
                     (turn["request_id"],))[0]
    if scenario == "rate_limited":
        assert chat_call["input_tokens"] is None and chat_call["usage_source"] == "unknown"


# --------------------------------------------------------------------------- idempotency


def test_repeated_key_replays_one_result(database, admin):
    import_document(admin)
    key, client_request_id = str(uuid4()), str(uuid4())
    first = ask(admin, key=key, client_request_id=client_request_id)
    second = ask(admin, key=key, client_request_id=client_request_id)
    assert first.status_code == second.status_code == 200
    first_events, second_events = events(first), events(second)
    for stream in (first_events, second_events):
        names = [name for name, _ in stream]
        assert names[0] == 'meta'
        assert names[1:-2] and all(name == 'delta' for name in names[1:-2])
        assert names[-2:] == ['citations', 'done']
    assert [name for name, _ in second_events] == ['meta', 'delta', 'citations', 'done']
    assert first_events[0][1]["message_id"] == second_events[0][1]["message_id"]
    assert first_events[0][1]["request_id"] == second_events[0][1]["request_id"]
    turn = turn_rows(database)[-1]
    calls = rows(database.database_url, "SELECT * FROM chat_model_calls WHERE request_id=%s", (turn["request_id"],))
    assert sorted(call["kind"] for call in calls) == ["chat", "embedding"]


def test_repeated_key_with_a_different_body_conflicts(database, admin):
    key = str(uuid4())
    assert ask(admin, key=key, client_request_id=str(uuid4())).status_code == 200
    clash = ask(admin, "另一个问题", key=key, client_request_id=str(uuid4()))
    assert clash.status_code == 409 and clash.json()["code"] == "conflict"


def test_client_request_id_is_bound_to_one_body(database, admin):
    client_request_id = str(uuid4())
    assert ask(admin, client_request_id=client_request_id).status_code == 200
    clash = ask(admin, client_request_id=client_request_id)
    assert clash.status_code == 409


def test_conversations_can_continue_and_are_private(database, admin, member):
    response = ask(admin)
    conversation_id = events(response)[0][1]["conversation_id"]
    reuse = ask(admin, conversation_id=conversation_id)
    assert reuse.status_code == 200
    assert events(reuse)[0][1]["conversation_id"] == conversation_id
    other, _ = member(["chat:use"])
    assert ask(other, conversation_id=conversation_id).status_code == 404
    assert ask(other, conversation_id=str(uuid4())).status_code == 404


@pytest.fixture()
def network(admin):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(admin.app, host="127.0.0.1", port=port, log_level="error"))
    thread = Thread(target=server.run, daemon=True)
    thread.start()
    deadline = monotonic() + 10
    while not server.started:
        assert thread.is_alive() and monotonic() < deadline
        sleep(0.01)
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=dict(admin.headers), timeout=10) as client:
        yield client
    server.should_exit = True
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_disconnect_leaves_no_completed_answer(database, admin, chat_server, network):
    chat_server.state.scenario = "slow"
    import_document(admin)
    key, client_id = str(uuid4()), str(uuid4())
    with network.stream("POST", "/api/chat", headers={"Idempotency-Key": key},
                        json={"question": QUESTION, "client_request_id": client_id}) as stream:
        for line in stream.iter_lines():
            if line.startswith("event: delta"):
                break
    deadline = monotonic() + 3
    while True:
        turn = turn_rows(database)[-1]
        if turn["state"] != "running":
            break
        assert monotonic() < deadline, "disconnected turn did not settle"
        sleep(0.02)
    assert turn["state"] == "cancelled"
    terminal = rows(database.database_url, "SELECT * FROM chat_terminal_events WHERE request_id=%s", (turn["request_id"],))
    assert len(terminal) == 1 and terminal[0]["final_answer"] is None
    retry = ask(admin, key=key, client_request_id=client_id)
    assert events(retry)[-1][0] == "error"


def test_missing_idempotency_key_is_rejected(database, admin):
    response = admin.post("/api/chat", json={"question": QUESTION, "client_request_id": str(uuid4())})
    assert response.status_code == 422


def test_question_over_the_token_budget_is_rejected(database, admin):
    long_question = "清洁" * 800
    response = ask(admin, long_question)
    assert response.status_code == 200
    parsed = events(response)
    assert parsed[0][0] == "meta" and parsed[0][1]["path"] == "retrieval"
    assert sum(event == "meta" for event, _ in parsed) == 1
    assert parsed[-1][0] == "error"
    assert parsed[-1][1]["code"] == "question_too_long"


@pytest.mark.parametrize("question", ["如何操作", "其他型号维护周期是多少", "E17 告警如何解决"])
def test_fixed_sufficiency_examples(database, admin, chat_server, question):
    import_document(admin)
    before = chat_server.state.calls()
    parsed = events(ask(admin, question))
    assert parsed[-1][0] == "done"
    sufficient = question.startswith("E17")
    assert parsed[-1][1]["evidence_status"] == ("used" if sufficient else "insufficient")
    assert chat_server.state.calls() - before == int(sufficient)


@pytest.mark.parametrize('limit', ['count', 'tokens'])
def test_prompt_trimming_rechecks_the_evidence_actually_sent(database, admin, chat_server, limit):
    texts = [
        'AX-100 何时清洁：本资料未提供 AX-100 清洁周期和清洁安排。'
        + ('本资料未提供 AX-100 清洁安排。' * 20 if limit == 'tokens' else ''),
        'AX-100 设备应每运行500小时清洁一次' + ('，商业发票须注明进口货物税号' * 20 if limit == 'tokens'
                                       else '。' + '商业发票须注明进口货物税号。' * 20) + '。',
    ]
    documents = []
    for position, text in enumerate(texts):
        response = admin.post('/api/documents/import', headers={'Idempotency-Key': str(uuid4())},
                              files={'files': (f'trimming-{position}.txt', text.encode(), 'text/plain')},
                              data={'acl': '{"global":true}'})
        task = response.json()['items'][0]
        assert ImportWorker(database).run_once(task_id=task['id'])
        assert admin.get(f"/api/tasks/{task['id']}").json()['status'] == 'ready'
        documents.append(task['document_id'])
    settings = database.model_copy(update={'chat_max_evidence': 1} if limit == 'count'
                                   else {'chat_max_prompt_tokens': 180})
    with TestClient(create_app(settings)) as client:
        client.headers.update(admin.headers)
        before = chat_server.state.calls()
        stream = events(ask(client))
    turn = turn_rows(database)[-1]
    assert [json.loads(item['identity'])[1] for item in turn['retrieval']['candidates']][:2] == documents
    assert [name for name, _ in stream] == ['meta', 'delta', 'done']
    assert stream[-1][1]['evidence_status'] == 'insufficient'
    assert '不足以回答' in stream[1][1]['content'] and '受限' not in stream[1][1]['content']
    assert chat_server.state.calls() == before
    assert turn['evaluation']['sufficient'] is False
    assert turn['evaluation']['retrieved']['sufficient'] is True
    assert turn['evaluation']['scope'] == 'prompt_text'
    if limit == 'tokens':
        prompt_entry = turn['evaluation']['prompt_evidence'][0]
        assert prompt_entry['span'] is not None and prompt_entry['characters'] < len(texts[0])
    assert turn['evaluation']['observations']['authorized_evidence_count'] == 1
    prompt_entries = turn['evaluation']['prompt_evidence']
    assert len(prompt_entries) == 1
    dependencies = rows(database.database_url, 'SELECT * FROM chat_used_evidence WHERE request_id=%s', (turn['request_id'],))
    assert len(dependencies) == 1
    dependency = dependencies[0]
    assert dependency['kind'] == 'document' and dependency['document_id'] == documents[0]
    assert dependency['displayed'] is False
    assert dependency['identity_key'] == prompt_entries[0]['identity']
    expected_identity = ['default', dependency['document_id'], dependency['document_version'],
                         dependency['chunk_id'], dependency['chunk_version']]
    assert json.loads(dependency['identity_key']) == expected_identity
    span = prompt_entries[0]['span']
    assert dependency['prompt_span'] == ({'start': span[0], 'end': span[1]} if span else None)
    assert turn['evidence_complete'] is True and turn['evidence_count'] == 1
    assert not rows(database.database_url, 'SELECT * FROM chat_citations WHERE request_id=%s', (turn['request_id'],))


def test_prompt_budget_includes_instructions_question_and_labels(database, admin, chat_server):
    import_document(admin)
    # The short support sentence fits 64 tokens, but system/question/labels do not.
    settings = database.model_copy(update={"chat_max_prompt_tokens": 64})
    client = TestClient(create_app(settings))
    client.headers.update(admin.headers)
    before = chat_server.state.calls()
    parsed = events(ask(client))
    assert [name for name, _ in parsed] == ['meta', 'delta', 'done']
    assert parsed[-1][1]['evidence_status'] == 'insufficient'
    assert turn_rows(database)[-1]['evaluation']['observations']['authorized_evidence_count'] == 0
    assert chat_server.state.calls() == before


def test_concurrent_begin_only_accepts_one_turn(database, admin, chat_server):
    import_document(admin)
    chat_server.state.scenario = "slow"
    key, client_id = str(uuid4()), str(uuid4())
    before = chat_server.state.calls()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(ask, admin, key=key, client_request_id=client_id) for _ in range(2)]
        responses = [f.result() for f in futures]
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert len(turn_rows(database)) == 1
    assert chat_server.state.calls() == before + 1


def test_abandoned_turn_recovers_but_live_turn_is_not_killed(database, admin, chat_server):
    import_document(admin)
    chat_server.state.scenario = "slow"
    key, client_id = str(uuid4()), str(uuid4())
    result = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(ask, admin, key=key, client_request_id=client_id)
        deadline = monotonic() + 10
        while not (turns := turn_rows(database)) or turns[-1]["state"] != "running":
            assert monotonic() < deadline
            sleep(0.02)
        request_id = turns[-1]["request_id"]
        with connect(database) as db:
            db.execute("UPDATE chat_turns SET accepted_at=now()-interval '10 minutes' WHERE request_id=%s", (request_id,))
        assert ask(admin, key=key, client_request_id=client_id).status_code == 409
        result = events(future.result())
    assert result[-1][0] == "done"
    # Simulate a process dying after acceptance, with no live advisory lock.
    with connect(database) as db:
        db.execute("DELETE FROM chat_terminal_events WHERE request_id=%s", (request_id,))
        db.execute("UPDATE chat_turns SET state='accepted' WHERE request_id=%s", (request_id,))
    repeated = ask(admin, key=key, client_request_id=client_id)
    assert events(repeated)[-1][1]["code"] == "interrupted"
    assert turn_rows(database)[-1]["state"] == "failed"
