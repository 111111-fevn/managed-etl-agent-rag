from contextlib import contextmanager
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg.errors import ForeignKeyViolation, UniqueViolation
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .auth import CurrentUser, Identity, load_identity, password_hasher, require_permission, unauthorized
from .bootstrap import ADMIN_PERMISSIONS
from .db import Db

router = APIRouter(tags=["组织与操作能力"])
Name = Annotated[str, Field(min_length=1, max_length=100, pattern=r"\S")]
Revision = Annotated[int, Field(ge=1)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DepartmentInput(Input):
    name: Name
    parent_id: str | None = None


class DepartmentUpdate(DepartmentInput):
    revision: Revision


class RoleInput(Input):
    name: Name
    permissions: list[str] = Field(default_factory=list)

    @field_validator("permissions")
    @classmethod
    def known_permissions(cls, value):
        if set(value) - set(ADMIN_PERMISSIONS):
            raise ValueError("未知操作能力")
        return sorted(set(value))


class RoleUpdate(RoleInput):
    revision: Revision


class UserInput(Input):
    username: Name
    display_name: Name
    password: str = Field(min_length=12, max_length=1024, repr=False)
    department_id: str | None = None
    role_ids: list[str] = Field(default_factory=list)
    enabled: bool = True


class UserUpdate(Input):
    revision: Revision
    display_name: Name | None = None
    password: str | None = Field(default=None, min_length=12, max_length=1024, repr=False)
    department_id: str | None = None
    role_ids: list[str] | None = None
    enabled: bool | None = None

    @model_validator(mode="after")
    def null_only_clears_department(self):
        for name in self.model_fields_set - {"department_id"}:
            if getattr(self, name) is None:
                raise ValueError("该字段不能清空")
        return self


_CAPABILITY_RESOURCES = {
    "knowledge": "知识条目", "faq": "FAQ", "gap": "知识缺口", "analytics": "分析", "audit": "审计",
    "department": "部门", "user": "用户", "role": "角色", "settings": "系统设置", "chat": "AI 对话",
}
_CAPABILITY_ACTIONS = {
    "read": "查看", "create": "新增", "import": "导入", "update": "修改", "delete": "删除", "acl": "内容授权",
    "assign": "分配", "mine": "挖掘", "publish": "发布", "reject": "拒绝", "cache": "缓存管理", "test": "测试", "use": "使用",
}
_CAPABILITIES_VIEW = {
    "items": [
        {
            "id": resource,
            "label": label,
            "children": [
                {"id": permission, "label": _CAPABILITY_ACTIONS[permission.split(":")[1]]}
                for permission in ADMIN_PERMISSIONS
                if permission.split(":")[0] == resource
            ],
        }
        for resource, label in _CAPABILITY_RESOURCES.items()
    ]
}


@router.get("/capabilities", dependencies=[Depends(require_permission("role:read"))])
def capabilities():
    return _CAPABILITIES_VIEW


@router.get("/organization/audits", dependencies=[Depends(require_permission("audit:read"))])
def organization_audits(db: Db, entity_id: str | None = None, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
    # This records organization changes only. Question/chat audits retain their
    # separate operations-scope rules and are never read through this endpoint.
    where = "WHERE entity_id=%s" if entity_id is not None else ""
    params = (entity_id,) if entity_id is not None else ()
    total = db.execute(f"SELECT count(*) AS n FROM organization_audits {where}", params).fetchone()["n"]
    if not total:
        return {"items": [], "total": 0}
    rows = db.execute(f"SELECT * FROM organization_audits {where} ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s",
                      (*params, page_size, (page-1)*page_size)).fetchall()
    return {"items": rows, "total": total}


USER_SELECT = (
    "SELECT u.id,u.username,u.display_name,u.department_id,u.enabled,u.revision,u.authz_revision,"
    "ARRAY(SELECT ur.role_id FROM user_roles ur WHERE ur.user_id=u.id ORDER BY ur.role_id) AS role_ids FROM users u "
)


@contextmanager
def organization_change(db, user: Identity, permission: str):
    # A single transaction-scoped lock covers tree checks and every identity/role
    # mutation, including re-authorization after a concurrent writer commits.
    db.execute("SELECT pg_advisory_xact_lock(721391048)")
    current = load_identity(db, user.id, user.session_id, require_live_session=True)
    if current is None:
        raise unauthorized()
    if permission not in current.permissions:
        raise HTTPException(403, "缺少操作能力")
    try:
        yield current
        db.commit()
    except UniqueViolation:
        raise HTTPException(409, "名称或账号已存在") from None
    except ForeignKeyViolation:
        raise HTTPException(409, "引用不存在或对象仍被使用，请先处理关联") from None


def check_revision(row, expected):
    if row is None:
        raise HTTPException(404, "对象不存在")
    if row["revision"] != expected:
        raise HTTPException(409, "数据已更新，请刷新后重试")


def audit(db, actor, kind, entity_id, action, before, after):
    db.execute(
        "INSERT INTO organization_audits(id,actor_id,actor_name,entity_type,entity_id,action,before_data,after_data) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        (str(uuid4()), actor.id, actor.display_name, kind, entity_id, action,
         Jsonb(before) if before is not None else None, Jsonb(after) if after is not None else None),
    )


def validate_parent(db, entity_id, parent_id):
    if parent_id is None:
        return
    if parent_id == entity_id:
        raise HTTPException(422, "部门不能指向自身或下级部门")
    check = db.execute(
        "WITH RECURSIVE ancestors AS (SELECT id,parent_id FROM departments WHERE id=%s "
        "UNION ALL SELECT d.id,d.parent_id FROM departments d JOIN ancestors a ON d.id=a.parent_id) "
        "SELECT count(*) AS found, COALESCE(bool_or(id=%s), false) AS has_cycle FROM ancestors",
        (parent_id, entity_id),
    ).fetchone()
    if not check["found"]:
        raise HTTPException(422, "上级部门不存在")
    if check["has_cycle"]:
        raise HTTPException(422, "部门不能指向自身或下级部门")


@router.get("/departments", dependencies=[Depends(require_permission("department:read"))])
def departments(db: Db, tree: bool = False, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), q: str = ""):
    if tree:
        # Include all ancestors in a tree; q applies only to the flat list.
        rows = db.execute("SELECT * FROM departments ORDER BY name,id").fetchall()
        nodes = {row["id"]: {**row, "children": []} for row in rows}
        roots = []
        for node in nodes.values():
            parent = nodes.get(node["parent_id"]) if node["parent_id"] is not None else None
            if parent is None:
                roots.append(node)
            else:
                parent["children"].append(node)
        return {"items": roots, "total": len(rows)}
    pattern = f"%{q}%"
    total = db.execute("SELECT count(*) AS n FROM departments WHERE name ILIKE %s", (pattern,)).fetchone()["n"]
    if not total:
        return {"items": [], "total": 0}
    rows = db.execute("SELECT * FROM departments WHERE name ILIKE %s ORDER BY name,id LIMIT %s OFFSET %s",
                      (pattern, page_size, (page-1)*page_size)).fetchall()
    return {"items": rows, "total": total}


@router.post("/departments", status_code=201)
def create_department(body: DepartmentInput, db: Db, user: CurrentUser):
    with organization_change(db, user, "department:create") as actor:
        entity_id = str(uuid4())
        validate_parent(db, entity_id, body.parent_id)
        row = db.execute("INSERT INTO departments(id,name,parent_id) VALUES (%s,%s,%s) RETURNING *",
                         (entity_id, body.name, body.parent_id)).fetchone()
        audit(db, actor, "department", entity_id, "create", None, row)
    return row


@router.put("/departments/{entity_id}")
def update_department(entity_id: str, body: DepartmentUpdate, db: Db, user: CurrentUser):
    with organization_change(db, user, "department:update") as actor:
        before = db.execute("SELECT * FROM departments WHERE id=%s", (entity_id,)).fetchone()
        check_revision(before, body.revision)
        validate_parent(db, entity_id, body.parent_id)
        row = db.execute("UPDATE departments SET name=%s,parent_id=%s,revision=revision+1 WHERE id=%s RETURNING *",
                         (body.name, body.parent_id, entity_id)).fetchone()
        audit(db, actor, "department", entity_id, "update", before, row)
    return row


@router.delete("/departments/{entity_id}", status_code=204)
def delete_department(entity_id: str, db: Db, user: CurrentUser, revision: int = Query(ge=1)):
    with organization_change(db, user, "department:delete") as actor:
        before = db.execute("SELECT * FROM departments WHERE id=%s", (entity_id,)).fetchone()
        check_revision(before, revision)
        db.execute("DELETE FROM departments WHERE id=%s", (entity_id,))
        audit(db, actor, "department", entity_id, "delete", before, None)
    return Response(status_code=204)


@router.get("/roles", dependencies=[Depends(require_permission("role:read"))])
def roles(db: Db, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), q: str = ""):
    pattern = f"%{q}%"
    total = db.execute("SELECT count(*) AS n FROM roles WHERE name ILIKE %s", (pattern,)).fetchone()["n"]
    if not total:
        return {"items": [], "total": 0}
    rows = db.execute("SELECT * FROM roles WHERE name ILIKE %s ORDER BY name,id LIMIT %s OFFSET %s",
                      (pattern, page_size, (page-1)*page_size)).fetchall()
    return {"items": rows, "total": total}


@router.post("/roles", status_code=201)
def create_role(body: RoleInput, db: Db, user: CurrentUser):
    with organization_change(db, user, "role:create") as actor:
        entity_id = str(uuid4())
        row = db.execute("INSERT INTO roles(id,name,permissions) VALUES (%s,%s,%s) RETURNING *",
                         (entity_id, body.name, body.permissions)).fetchone()
        audit(db, actor, "role", entity_id, "create", None, row)
    return row


@router.put("/roles/{entity_id}")
def update_role(entity_id: str, body: RoleUpdate, db: Db, user: CurrentUser):
    with organization_change(db, user, "role:update") as actor:
        before = db.execute("SELECT * FROM roles WHERE id=%s", (entity_id,)).fetchone()
        check_revision(before, body.revision)
        row = db.execute("UPDATE roles SET name=%s,permissions=%s,revision=revision+1 WHERE id=%s RETURNING *",
                         (body.name, body.permissions, entity_id)).fetchone()
        if before["permissions"] != row["permissions"]:
            db.execute("UPDATE users SET authz_revision=authz_revision+1 WHERE id IN "
                       "(SELECT user_id FROM user_roles WHERE role_id=%s)", (entity_id,))
        audit(db, actor, "role", entity_id, "update", before, row)
    return row


@router.delete("/roles/{entity_id}", status_code=204)
def delete_role(entity_id: str, db: Db, user: CurrentUser, revision: int = Query(ge=1)):
    with organization_change(db, user, "role:delete") as actor:
        before = db.execute("SELECT * FROM roles WHERE id=%s", (entity_id,)).fetchone()
        check_revision(before, revision)
        db.execute("DELETE FROM roles WHERE id=%s", (entity_id,))
        audit(db, actor, "role", entity_id, "delete", before, None)
    return Response(status_code=204)


def assign_roles(db, entity_id, role_ids, actor):
    if "user:assign" not in actor.permissions:
        raise HTTPException(403, "缺少角色分配能力")
    db.execute("DELETE FROM user_roles WHERE user_id=%s", (entity_id,))
    unique_roles = sorted(set(role_ids))
    if unique_roles:
        db.execute("INSERT INTO user_roles(user_id,role_id) SELECT %s,unnest(%s::text[])", (entity_id, unique_roles))


@router.get("/users", dependencies=[Depends(require_permission("user:read"))])
def users(db: Db, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), q: str = ""):
    pattern = f"%{q}%"
    total = db.execute("SELECT count(*) AS n FROM users WHERE username ILIKE %s OR display_name ILIKE %s",
                       (pattern, pattern)).fetchone()["n"]
    if not total:
        return {"items": [], "total": 0}
    rows = db.execute(USER_SELECT + "WHERE u.username ILIKE %s OR u.display_name ILIKE %s "
                      "ORDER BY u.username,u.id LIMIT %s OFFSET %s", (pattern, pattern, page_size, (page-1)*page_size)).fetchall()
    return {"items": rows, "total": total}


@router.post("/users", status_code=201)
def create_user(body: UserInput, db: Db, user: CurrentUser):
    with organization_change(db, user, "user:create") as actor:
        entity_id = str(uuid4())
        db.execute("INSERT INTO users(id,username,display_name,password_hash,department_id,enabled) VALUES (%s,%s,%s,%s,%s,%s)",
                   (entity_id, body.username, body.display_name, password_hasher.hash(body.password), body.department_id, body.enabled))
        if body.role_ids:
            assign_roles(db, entity_id, body.role_ids, actor)
        row = db.execute(USER_SELECT + "WHERE u.id=%s", (entity_id,)).fetchone()
        audit(db, actor, "user", entity_id, "create", None, row)
    return row


@router.put("/users/{entity_id}")
def update_user(entity_id: str, body: UserUpdate, db: Db, user: CurrentUser):
    changes = body.model_dump(exclude_unset=True, exclude={"revision", "role_ids", "password"})
    permission = "user:update" if changes or "password" in body.model_fields_set else "user:assign"
    with organization_change(db, user, permission) as actor:
        before = db.execute(USER_SELECT + "WHERE u.id=%s", (entity_id,)).fetchone()
        check_revision(before, body.revision)
        if "role_ids" in body.model_fields_set:
            assign_roles(db, entity_id, body.role_ids, actor)
        if "password" in body.model_fields_set:
            changes["password_hash"] = password_hasher.hash(body.password)
        # Column names come only from the fixed Pydantic fields, never request keys.
        assignments = [f"{name}=%s" for name in changes]
        assignments.append("revision=revision+1")
        if {"department_id", "enabled", "role_ids"} & body.model_fields_set:
            assignments.append("authz_revision=authz_revision+1")
        db.execute(f"UPDATE users SET {','.join(assignments)} WHERE id=%s", (*changes.values(), entity_id))
        row = db.execute(USER_SELECT + "WHERE u.id=%s", (entity_id,)).fetchone()
        after = {**row}
        if "password" in body.model_fields_set:
            after["password_changed"] = True
        audit(db, actor, "user", entity_id, "update", before, after)
    return row


@router.delete("/users/{entity_id}", status_code=204)
def delete_user(entity_id: str, db: Db, user: CurrentUser, revision: int = Query(ge=1)):
    with organization_change(db, user, "user:delete") as actor:
        before = db.execute(USER_SELECT + "WHERE u.id=%s", (entity_id,)).fetchone()
        check_revision(before, revision)
        db.execute("DELETE FROM users WHERE id=%s", (entity_id,))
        audit(db, actor, "user", entity_id, "delete", before, None)
    return Response(status_code=204)
