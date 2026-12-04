from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import uuid4

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from pwdlib import PasswordHash
from psycopg import Connection

from .config import Settings
from .db import Db

router = APIRouter(prefix="/auth", tags=["身份"])
password_hasher = PasswordHash.recommended()
# Equal-cost verification for an unknown username, with no account information in errors.
_dummy_hash = password_hasher.hash(str(uuid4()))
_bearer = HTTPBearer(auto_error=False)


class Identity(BaseModel):
    id: str
    username: str
    display_name: str
    department_id: str | None
    role_ids: list[str]
    permissions: list[str]
    enabled: bool
    authz_revision: int
    session_id: str | None = Field(default=None, exclude=True)


class LoginInput(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=1024)


class LoginResult(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    user: Identity


def unauthorized() -> HTTPException:
    return HTTPException(401, "登录凭据无效或会话已失效", headers={"WWW-Authenticate": "Bearer"})


_IDENTITY_COLUMNS = (
    "u.id,u.username,u.display_name,u.department_id,u.enabled,u.authz_revision,"
    "ARRAY(SELECT r.id FROM roles r JOIN user_roles ur ON ur.role_id=r.id WHERE ur.user_id=u.id ORDER BY r.id) AS role_ids,"
    "ARRAY(SELECT DISTINCT perm FROM roles r JOIN user_roles ur ON ur.role_id=r.id "
    "CROSS JOIN LATERAL unnest(r.permissions) AS perm WHERE ur.user_id=u.id ORDER BY perm) AS permissions"
)


def load_identity(
    connection: Connection,
    user_id: str,
    session_id: str | None = None,
    *,
    require_live_session: bool = False,
) -> Identity | None:
    if require_live_session:
        if not session_id:
            return None
        row = connection.execute(
            f"SELECT {_IDENTITY_COLUMNS} FROM auth_sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.id=%s AND s.user_id=%s AND s.revoked_at IS NULL "
            "AND s.expires_at>clock_timestamp() AND u.enabled=true",
            (session_id, user_id),
        ).fetchone()
    else:
        row = connection.execute(
            f"SELECT {_IDENTITY_COLUMNS} FROM users u WHERE u.id=%s AND u.enabled=true",
            (user_id,),
        ).fetchone()
    if row is None:
        return None
    return Identity(**row, session_id=session_id)


def authorize_bearer(db: Connection, settings: "Settings", credentials: HTTPAuthorizationCredentials | None) -> Identity:
    """Revalidate a bearer token: claims, a live session and the current identity.

    Long-lived callers (streaming turns) re-run this before every persisted batch, so a
    revoked session, expired token, disabled account or changed role stops further output.
    """
    if credentials is None:
        raise unauthorized()
    try:
        claims = jwt.decode(
            credentials.credentials, settings.jwt_secret.get_secret_value(),
            algorithms=["HS256"], issuer=settings.jwt_issuer,
            options={"require": ["sub", "sid", "iat", "exp", "iss"]},
        )
        if not isinstance(claims["sub"], str) or not isinstance(claims["sid"], str):
            raise unauthorized()
    except jwt.InvalidTokenError:
        raise unauthorized() from None
    identity = load_identity(db, claims["sub"], claims["sid"], require_live_session=True)
    if identity is None:
        raise unauthorized()
    return identity


def get_current_user(
    request: Request,
    db: Db,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Identity:
    return authorize_bearer(db, request.app.state.settings, credentials)


CurrentUser = Annotated[Identity, Depends(get_current_user)]


def require_permission(permission: str):
    def check(user: CurrentUser) -> Identity:
        if permission not in user.permissions:
            raise HTTPException(403, "缺少操作能力")
        return user
    return check


@router.post("/login", response_model=LoginResult)
def login(body: LoginInput, request: Request, db: Db):
    user = db.execute(
        "SELECT id,password_hash,enabled FROM users WHERE username=%s", (body.username,)
    ).fetchone()
    verified = password_hasher.verify(body.password, user["password_hash"] if user else _dummy_hash)
    if not verified or user is None or not user["enabled"]:
        raise unauthorized()
    identity = load_identity(db, user["id"])
    if identity is None:
        raise unauthorized()
    settings = request.app.state.settings
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=settings.access_token_minutes)
    session_id = str(uuid4())
    db.execute(
        "INSERT INTO auth_sessions(id,user_id,expires_at) VALUES (%s,%s,%s)",
        (session_id, user["id"], expires_at),
    )
    db.commit()
    token = jwt.encode(
        {"sub": user["id"], "sid": session_id, "iat": now, "exp": expires_at, "iss": settings.jwt_issuer},
        settings.jwt_secret.get_secret_value(), algorithm="HS256",
    )
    return LoginResult(access_token=token, expires_at=expires_at, user=identity)


@router.get("/me", response_model=Identity)
def me(user: CurrentUser):
    return user


@router.post("/logout", status_code=204)
def logout(user: CurrentUser, db: Db):
    db.execute("UPDATE auth_sessions SET revoked_at=now() WHERE id=%s", (user.session_id,))
    db.commit()
    return Response(status_code=204)
