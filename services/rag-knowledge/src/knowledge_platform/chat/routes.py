"""HTTP surface for personal conversations, authorized chat and citation reads.

The route owns input validation, the SSE framing and the connection lifetime. It never
builds an authorization set, source SQL or the prompt: those live in the service, so the
same rules apply whether a turn is served, replayed or cancelled by a disconnect.
"""
from __future__ import annotations

import json
from contextlib import aclosing
from dataclasses import dataclass
from importlib import import_module

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from typing import Annotated

from ..auth import CurrentUser, Identity, get_current_user, require_permission
from ..config import Settings
from ..db import Db
from ..models import ModelError
from .evidence import read_citation
from .service import ChatCommand, ChatService, Replay, Turn

router = APIRouter(tags=["问答"])
_bearer = HTTPBearer(auto_error=False)

retrieval = import_module("app.modules.4_retrievalAndFusion")
Deadline = import_module("app.models.deadline").Deadline

QUESTION_LIMIT = 2000
KEY_LIMIT = 200


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=QUESTION_LIMIT)
    client_request_id: str = Field(min_length=1, max_length=KEY_LIMIT)
    conversation_id: str | None = Field(default=None, max_length=KEY_LIMIT)


@dataclass
class ChatContext:
    service: ChatService
    settings: Settings
    credentials: HTTPAuthorizationCredentials | None


def _context(request: Request, credentials: HTTPAuthorizationCredentials | None) -> ChatContext:
    return ChatContext(service=request.app.state.chat_service, settings=request.app.state.settings,
                       credentials=credentials)


def _frame(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _idempotency_key(request: Request) -> str:
    key = (request.headers.get("idempotency-key") or "").strip()
    if not key or len(key) > KEY_LIMIT:
        raise HTTPException(422, "需要有效的 Idempotency-Key")
    return key


@router.post("/chat")
async def create_chat(
    payload: ChatRequest,
    request: Request,
    db: Db,
    actor: Identity = Depends(get_current_user),
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)] = None,
):
    context = _context(request, credentials)
    command = ChatCommand(question=payload.question, client_request_id=payload.client_request_id,
                          conversation_id=payload.conversation_id, idempotency_key=_idempotency_key(request))
    outcome = context.service.begin_turn(db, actor, command)
    if isinstance(outcome, Replay):
        return StreamingResponse(_replay(context, actor, outcome), media_type="text/event-stream")
    handle = None
    try:
        handle = context.service.open_model()
    except Exception as exc:
        if handle is not None:
            handle.close()
        error = exc if isinstance(exc, ModelError) else ModelError("chat_unavailable", "问答服务暂不可用，请稍后重试")
        context.service.fail_before_stream(outcome, error)
        raise HTTPException(error.status_code, error.detail) from None
    return StreamingResponse(_stream(context, actor, outcome, handle), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def _stream(context: ChatContext, actor: Identity, turn: Turn, handle):
    """Explicitly close the nested generator when ASGI disconnects at an outer yield."""
    cancellation = Deadline(context.settings.chat_turn_seconds)
    content_observed = False
    try:
        async with aclosing(context.service.stream_turn(actor, turn, credentials=context.credentials,
                                                       handle=handle, cancellation=cancellation)) as outputs:
            async for output in outputs:
                if not content_observed and output.event == 'delta' and output.payload.get('content'):
                    await run_in_threadpool(context.service.observe_content, turn.request_id)
                    content_observed = True
                yield _frame(output.event, output.payload)
    finally:
        cancellation.cancel()
        handle.runtime.cancel_chat()
        handle.close()


async def _replay(context: ChatContext, actor: Identity, replay: Replay):
    async for output in context.service.replay_turn(actor, replay, credentials=context.credentials):
        yield _frame(output.event, output.payload)


@router.get("/chat/conversations")
async def list_chat_conversations(request: Request, db: Db, actor: Identity = Depends(require_permission("chat:use"))):
    return {"items": request.app.state.chat_service.list_conversations(db, actor)}


@router.get("/chat/conversations/{conversation_id}")
async def get_chat_conversation(conversation_id: str, request: Request, db: Db,
                                actor: Identity = Depends(require_permission("chat:use"))):
    result = request.app.state.chat_service.read_conversation(db, actor, conversation_id)
    if result is None:
        raise HTTPException(404, "会话不存在")
    return result


@router.delete("/chat/conversations/{conversation_id}", status_code=204)
async def delete_chat_conversation(conversation_id: str, request: Request, db: Db,
                                   actor: Identity = Depends(require_permission("chat:use"))):
    if not request.app.state.chat_service.delete_conversation(db, actor, conversation_id):
        raise HTTPException(404, "会话不存在")
    return None


@router.get("/citations/{citation_id}")
async def read_chat_citation(citation_id: str, db: Db, actor: Identity = Depends(get_current_user)):
    view = read_citation(db, actor, citation_id)
    if view is None:
        raise HTTPException(404, "引用不可用")
    return {
        "id": view.id, "label": view.label, "kind": view.kind,
        "knowledge_base_id": view.knowledge_base_id, "document_id": view.document_id,
        "document_version": view.document_version, "document_title": view.document_title,
        "chunk_id": view.chunk_id, "chunk_version": view.chunk_version, "snapshot_id": view.snapshot_id,
        "source": view.source, "span": view.span, "links": view.links,
        "faq_id": view.faq_id, "faq_version": view.faq_version,
    }
