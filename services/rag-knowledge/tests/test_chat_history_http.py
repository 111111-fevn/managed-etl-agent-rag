"""HTTP history ownership and transitive authorization through the real retrieval chain."""
from uuid import uuid4

from test_chat_http import (chat_server, settings, database, clean, admin, member,
                            import_document, ask, events, QUESTION, rows, create)


def conversation(response):
    stream = events(response)
    assert stream[-1][0] == "done", response.text
    return stream[0][1]["conversation_id"]


def test_owned_history_is_sent_to_model_and_revocation_blocks_derived_answers(admin, member, chat_server, settings):
    document_id = import_document(admin)
    first = conversation(ask(admin))
    other, _ = member(["chat:use", "knowledge:read"])
    assert other.get(f"/api/chat/conversations/{first}").status_code == 404
    assert other.delete(f"/api/chat/conversations/{first}").status_code == 404
    assert not other.get("/api/chat/conversations").json()["items"]
    assert ask(other, conversation_id=first).status_code == 404
    second = ask(admin, conversation_id=first)
    assert conversation(second) == first
    submitted = chat_server.state.requests[-1]["messages"]
    assert any(m["role"] == "assistant" and "500" in m["content"] for m in submitted)
    assert len(admin.get(f"/api/chat/conversations/{first}").json()["messages"]) == 2
    revision = admin.get(f"/api/documents/{document_id}").json()["revision"]
    assert admin.put(f"/api/documents/{document_id}/acl", json={"revision": revision, "global": False}).status_code == 200
    hidden = admin.get(f"/api/chat/conversations/{first}").json()["messages"]
    assert all(m["answer"] == "该回答所依据的资料已不可用" for m in hidden)
    assert all(m["question"] == QUESTION for m in hidden)
    # A new readable document permits a model call, but cannot revive the old answers.
    import_document(admin, name="fresh.txt")
    third = ask(admin, conversation_id=first)
    assert conversation(third) == first
    assert not any(m["role"] == "assistant" for m in chat_server.state.requests[-1]["messages"])
    assert admin.delete(f"/api/chat/conversations/{first}").status_code == 204
    assert admin.get(f"/api/chat/conversations/{first}").status_code == 404
    assert not admin.get("/api/chat/conversations").json()["items"]
    assert ask(admin, conversation_id=first).status_code == 404
    other.close()


def test_revoked_chat_capability_blocks_owned_history(admin, member):
    import_document(admin)
    role = create(admin, "roles", name=f"history-{uuid4()}", permissions=["chat:use", "knowledge:read"])
    owner, _ = member([], roles=[role["id"]])
    own = conversation(ask(owner))
    assert owner.get(f"/api/chat/conversations/{own}").status_code == 200
    revoked = admin.put(f"/api/roles/{role['id']}", json={
        "revision": role["revision"], "name": role["name"], "permissions": ["knowledge:read"]})
    assert revoked.status_code == 200
    assert owner.get("/api/auth/me").json()["permissions"] == ["knowledge:read"]
    assert owner.get("/api/chat/conversations").status_code == 403
    assert owner.get(f"/api/chat/conversations/{own}").status_code == 403
    assert owner.delete(f"/api/chat/conversations/{own}").status_code == 403
    owner.close()
