"""Knowledge HTTP seam: capability gates and current authorization projections."""
import hashlib
import json
from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from psycopg import IntegrityError

from ..auth import CurrentUser
from ..db import Db
from ..models import ModelError
from . import service
from .access import managed_document, require, require_governance
from .index import SourceIndex
from .ingestion import retrieval

router = APIRouter(tags=["知识"])


def one_document(db, user, document_id):
    require(user, "knowledge:read")
    rows, _ = service.document_rows(db, user, document_id=document_id, page_size=1, with_total=False)
    if not rows:
        raise HTTPException(404, "资源不存在")
    return rows[0]


def submit(db, user, settings, **command):
    try:
        return service.submit(db, user, settings, **command)
    except IntegrityError:
        raise HTTPException(409, "授权主体不存在或已被更新") from None
    except ModelError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None


@router.post("/documents/import", status_code=202)
async def import_document(request: Request, db: Db, user: CurrentUser,
                          files: Annotated[list[UploadFile], File()],
                          category: Annotated[str, Form(max_length=100)] = "",
                          acl: Annotated[str, Form()] = "{}",
                          key: Annotated[str | None, Header(alias="Idempotency-Key")] = None):
    require(user, "knowledge:import")
    if not key or not key.strip() or len(key) > 200:
        raise HTTPException(422, "需要有效的 Idempotency-Key")
    try:
        access = service.ACL.model_validate_json(acl)
    except ValueError:
        raise HTTPException(422, "ACL 参数不合法") from None
    settings = request.app.state.settings
    items = []
    for file in files:
        supplied_name = file.filename or ""
        filename = PurePosixPath(supplied_name.replace("\\", "/")).name
        extension = PurePosixPath(filename).suffix.lower().lstrip(".")
        try:
            raw = await file.read(settings.knowledge_upload_bytes + 1)
            if not raw:
                raise ValueError("文件为空或超过大小上限")
            if len(raw) > settings.knowledge_upload_bytes:
                raise HTTPException(413, "文件超过单文件大小上限")
            if extension not in {"pdf", "md", "docx", "txt"}:
                raise ValueError("仅支持 PDF、MD、DOCX、TXT")
            if not filename or filename in {".", ".."} or any(ord(char) < 32 for char in filename):
                raise ValueError("文件名不合法")
            if extension == "pdf" and not raw.startswith(b"%PDF-"):
                raise ValueError("PDF 文件头不合法")
            if extension == "docx" and not _is_docx(raw):
                raise ValueError("DOCX 文件结构不合法")
            if extension in {"md", "txt"} and (raw.startswith(b"PK\x03\x04") or raw.startswith(b"%PDF-")):
                raise ValueError("文件内容与扩展名不匹配")
            identity = f"{key}:{len(items)}:{filename}"
            per_file_key = hashlib.sha256(identity.encode()).hexdigest()
            task = submit(db, user, settings, raw=raw, filename=filename, title=filename[:200],
                          category=category, acl=access, key=per_file_key, action="import")
            items.append({"filename": filename, "status": "queued", **task})
        except HTTPException as exc:
            if exc.status_code == 409 or (exc.status_code == 413 and len(files) == 1):
                raise
            items.append({"filename": filename or supplied_name, "status": "failed", "error": exc.detail})
        except ValueError as exc:
            items.append({"filename": filename or supplied_name, "status": "failed", "error": str(exc)})
        finally:
            await file.close()
    if items and all(item["status"] == "failed" for item in items):
        raise HTTPException(422, detail={"items": items, "total": len(items)})
    return {"items": items, "total": len(items),
            "succeeded": sum(item["status"] == "queued" for item in items),
            "failed": sum(item["status"] == "failed" for item in items)}


def _is_docx(raw: bytes) -> bool:
    from io import BytesIO
    from zipfile import BadZipFile, ZipFile

    try:
        with ZipFile(BytesIO(raw)) as archive:
            names = archive.namelist()
            return "[Content_Types].xml" in names and "word/document.xml" in names
    except BadZipFile:
        return False


@router.post("/documents", status_code=202)
def create_document(body: service.CreateDocument, request: Request, db: Db, user: CurrentUser,
                    key: Annotated[str | None, Header(alias="Idempotency-Key")] = None):
    task = submit(db, user, request.app.state.settings, raw=body.content.encode(), filename="created.txt", title=body.title,
                  category=body.category, acl=body.acl, key=key, action="create")
    return {"items": [task], "total": 1}


@router.get("/documents")
def documents(db: Db, user: CurrentUser, view: Literal["read", "manage"] = "read", q: str = Query(default="", max_length=200),
              page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100)):
    if view == "manage":
        require_governance(user)
    else:
        require(user, "knowledge:read")
    rows, total = service.document_rows(
        db, user, manage=view == "manage", q=q, page=page, page_size=page_size, include_body=False
    )
    return {"items": service.project_documents(db, rows, manage=view == "manage"), "total": total}


@router.get("/documents/{document_id}")
def document(document_id: str, db: Db, user: CurrentUser):
    row = one_document(db, user, document_id)
    return {**service.document_projection(db, row), "content": row["body"]}


@router.post("/documents/{document_id}/reindex", status_code=202)
def reindex_document(document_id: str, body: service.ReindexProfile, request: Request, db: Db, user: CurrentUser,
                    key: Annotated[str | None, Header(alias="Idempotency-Key")] = None):
    require(user, "knowledge:update")
    require_governance(user)
    if not key:
        raise HTTPException(422, "需要有效的 Idempotency-Key")
    try:
        task = service.reindex_document(db, user, request.app.state.settings, document_id, body,
                                        request.state.request_id, key)
        return {"items": [task], "total": 1}
    except ModelError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except IntegrityError:
        raise HTTPException(409, "重建请求已被更新，请重试") from None


@router.get("/documents/{document_id}/chunks")
def chunks(document_id: str, request: Request, db: Db, user: CurrentUser,
           page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100)):
    require(user, "knowledge:read")
    index = SourceIndex(request.app.state.settings)
    active = index.pin_active(db, user)
    if document_id not in active.published_versions:
        raise HTTPException(404, "资源不存在")
    scope = index.source_scope(active)
    # Use the exact version captured with active, never recombine independently read pointers.
    row = db.execute("SELECT chunk_manifest FROM knowledge_document_versions WHERE document_id=%s AND version=%s",
                     (document_id, active.published_versions[document_id])).fetchone()
    manifest = row["chunk_manifest"]
    identities = [
        retrieval.EvidenceIdentity.from_key(entry["identity"])
        for entry in manifest[(page-1)*page_size:page*page_size]
    ]
    items = []
    for identity, content in zip(identities, index.read_many(identities, scope=scope)):
        if content:
            items.append({"id": identity.chunk_id, "knowledge_base_id": identity.knowledge_base_id,
                          "document_id": identity.document_id, "document_version": identity.document_version,
                          "chunk_version": identity.chunk_version, "text": content.text,
                          "order": content.source["order"], "source": content.source})
    return {"items": items, "total": len(manifest)}


@router.get("/documents/{document_id}/download")
def download(document_id: str, db: Db, user: CurrentUser):
    row = one_document(db, user, document_id)
    upload = db.execute("SELECT content,original_filename FROM knowledge_uploads WHERE id=%s", (row["upload_id"],)).fetchone()
    suffix = PurePosixPath(upload["original_filename"].lower()).suffix
    media_type = {".pdf": "application/pdf",
                  ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                  ".md": "text/markdown", ".txt": "text/plain"}.get(suffix, "application/octet-stream")
    return Response(bytes(upload["content"]), media_type=media_type, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(upload['original_filename'], safe='')}"})


@router.put("/documents/{document_id}/content", status_code=202)
def revise_content(document_id: str, body: service.ReviseDocument, request: Request, db: Db, user: CurrentUser):
    try:
        return {"items": [service.revise_document(db, user, request.app.state.settings, document_id, body,
                                                     request.state.request_id)], "total": 1}
    except ModelError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except IntegrityError:
        raise HTTPException(409, "文档已被更新，请重新加载") from None


@router.put("/documents/{document_id}/chunks/{chunk_id}", status_code=202)
def revise_chunk(document_id: str, chunk_id: str, body: service.ReviseChunk, request: Request,
                 db: Db, user: CurrentUser):
    try:
        task = service.revise_chunk(db, user, request.app.state.settings, document_id, chunk_id,
                                    body, request.state.request_id)
        return {"items": [task], "total": 1}
    except ModelError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except IntegrityError:
        raise HTTPException(409, "文档已被更新，请重新加载") from None


@router.put("/documents/{document_id}/status")
def change_status(document_id: str, body: service.StatusChange, request: Request, db: Db, user: CurrentUser):
    return service.change_status(db, user, document_id, body, request.state.request_id)


@router.delete("/documents/{document_id}")
def delete_document(document_id: str, request: Request, db: Db, user: CurrentUser,
                   revision: int = Query(gt=0)):
    return service.delete_document(db, user, document_id, revision, request.state.request_id)


@router.put("/documents/{document_id}/acl")
def change_acl(document_id: str, body: service.ACLChange, request: Request, db: Db, user: CurrentUser):
    try:
        return service.replace_acl(db, user, document_id, body, request.state.request_id)
    except IntegrityError:
        raise HTTPException(409, "授权主体不存在或已被更新") from None


@router.put("/documents/{document_id}/managers")
def change_managers(document_id: str, body: service.ManagerChange, request: Request, db: Db, user: CurrentUser):
    try:
        return service.replace_managers(db, user, document_id, body, request.state.request_id)
    except IntegrityError:
        raise HTTPException(409, "管理人不存在或已被更新") from None


@router.get("/tasks")
def tasks(db: Db, user: CurrentUser, page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100)):
    require_governance(user)
    rows, total = service.task_rows(db, user, page=page, page_size=page_size)
    return {"items": [service.task_projection(db, user, row) for row in rows], "total": total}


@router.get("/tasks/{task_id}")
def task(task_id: str, db: Db, user: CurrentUser):
    require_governance(user)
    rows, _ = service.task_rows(db, user, task_id=task_id, page_size=1, with_total=False)
    if not rows:
        raise HTTPException(404, "资源不存在")
    return service.task_projection(db, user, rows[0])


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: str, body: service.CancelTask, request: Request, db: Db, user: CurrentUser):
    """Authorized cancellation; the same projection as the read path."""
    return service.cancel(db, user, task_id, body, request.state.request_id)


@router.post("/tasks/{task_id}/retry")
def retry_task(task_id: str, body: service.RetryTask, request: Request, db: Db, user: CurrentUser):
    """Explicit retry of a safely failed task; UNKNOWN is never retried around adjudication."""
    return service.retry(db, user, request.app.state.settings, task_id, body, request.state.request_id)


@router.post("/tasks/{task_id}/adjudicate")
def adjudicate_task(task_id: str, body: service.AdjudicateTask, request: Request, db: Db, user: CurrentUser):
    """Maintenance entry: an operator decides an uncertain request from saved evidence."""
    return service.adjudicate(db, user, request.app.state.settings, task_id, body, request.state.request_id)


@router.get("/directory")
def directory(db: Db, user: CurrentUser, purpose: Literal["knowledge_acl", "knowledge_managers", "user_roles", "user_department", "faq_acl"],
              document_id: str | None = None, faq_id: str | None = None, q: str = Query(default="", max_length=100)):
    if purpose.startswith("knowledge_"):
        require(user, "knowledge:acl" if purpose == "knowledge_acl" else "knowledge:assign")
        managed_document(db, user, document_id)
        kinds = ("departments", "roles", "users") if purpose == "knowledge_acl" else ("users",)
    elif purpose == "faq_acl":
        require(user, "faq:acl")
        if faq_id:
            from ..faq.access import maintained
            maintained(db, user, faq_id)
        kinds = ("departments", "roles", "users")
    elif purpose == "user_roles":
        require(user, "user:assign")
        kinds = ("roles",)
    else:
        if not {"user:create", "user:update"}.intersection(user.permissions):
            raise HTTPException(403, "缺少操作能力")
        kinds = ("departments",)
    result = {"departments": [], "roles": [], "users": []}
    for kind in kinds:
        name = "display_name" if kind == "users" else "name"
        result[kind] = db.execute(f"SELECT id,{name} AS name FROM {kind} WHERE {name} ILIKE %s " +
            ("AND enabled " if kind == "users" else "") + f"ORDER BY {name},id LIMIT 20", (f"%{q}%",)).fetchall()
    return result


@router.get("/documents/{document_id}/audits")
def audits(document_id: str, db: Db, user: CurrentUser, page: int = Query(default=1, ge=1),
           page_size: int = Query(default=20, ge=1, le=100)):
    require(user, "audit:read")
    managed_document(db, user, document_id)
    total = db.execute("SELECT count(*) AS n FROM knowledge_audits WHERE document_id=%s", (document_id,)).fetchone()["n"]
    if not total:
        return {"items": [], "total": 0}
    rows = db.execute(
        "SELECT * FROM knowledge_audits WHERE document_id=%s ORDER BY created_at DESC,id LIMIT %s OFFSET %s",
        (document_id, page_size, (page-1)*page_size),
    ).fetchall()
    return {"items": rows, "total": total}
