"""Persistent model configuration. Secrets stay encrypted and never enter history."""
import base64
import hashlib
import json
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from psycopg import Connection
from psycopg.types.json import Jsonb

from .auth import Identity, require_permission
from .config import Settings
from .db import Db, connect

router = APIRouter(prefix="/settings", tags=["模型设置"])
KINDS = ("embedding", "chat")
DEFAULTS = {"embedding": {"base_url": "", "model": "", "dimension": None, "timeout": 30},
            "chat": {"base_url": "", "model": "", "timeout": 30}}


class SecretUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["keep", "replace", "clear"] = "keep"
    value: SecretStr | None = None

    @model_validator(mode="after")
    def explicit_value(self):
        if self.operation == "replace" and (self.value is None or not self.value.get_secret_value()):
            raise ValueError("replace requires a value")
        if self.operation != "replace" and self.value is not None:
            raise ValueError("only replace accepts a value")
        return self


class ModelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str | None = Field(default=None, max_length=2000)
    model: str | None = Field(default=None, max_length=200)
    dimension: int | None = Field(default=None, gt=0, le=65536)
    timeout: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    api_key: SecretUpdate = Field(default_factory=SecretUpdate)


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    embedding: ModelUpdate | None = None
    chat: ModelUpdate | None = None


@lru_cache(maxsize=8)
def _fernet_for_material(material: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"knowledge-model-settings-v1:" + material.encode()).digest()))


def cipher(settings: Settings) -> Fernet:
    material = (settings.model_settings_encryption_key or settings.jwt_secret).get_secret_value()
    return _fernet_for_material(material)


def load_stored(db: Connection, *, lock: bool = False) -> dict:
    if lock:
        db.execute("INSERT INTO model_settings(singleton) VALUES (true) ON CONFLICT DO NOTHING")
    row = db.execute("SELECT * FROM model_settings WHERE singleton=true" + (" FOR UPDATE" if lock else "")).fetchone()
    return row or {"revision": 0, "embedding": {}, "chat": {}, "embedding_key": None, "chat_key": None}


def effective_configuration(stored: dict, settings: Settings, kind: str) -> tuple[dict, dict]:
    values, sources = {}, {}
    for field, default in DEFAULTS[kind].items():
        environment = getattr(settings, f"{kind}_{field}")
        if environment is not None:
            values[field], sources[field] = environment, "env"
        elif field in stored[kind]:
            values[field], sources[field] = stored[kind][field], "db"
        else:
            values[field], sources[field] = settings.model_request_timeout if field == "timeout" else default, "default"
    sources["api_key"] = "env" if getattr(settings, f"{kind}_api_key") is not None else ("db" if stored[f"{kind}_key"] else "default")
    return values, sources


def endpoint_for(config: dict, kind: str) -> str:
    return config["base_url"].rstrip("/") + ("/embeddings" if kind == "embedding" else "/chat/completions")


def validate_endpoint_url(config: dict, kind: str):
    """Reject unsafe URL content before it can enter a projection or version hash."""
    if not config["base_url"]:
        return
    try:
        parsed = urlsplit(endpoint_for(config, kind))
    except ValueError:
        raise HTTPException(422, "模型端点 URL 不合法") from None
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise HTTPException(422, "模型端点 URL 不合法；不能包含凭据、query 或 fragment")


def validate_endpoint(config: dict, settings: Settings, kind: str):
    validate_endpoint_url(config, kind)
    allowed = {entry.strip() for entry in settings.model_endpoint_allowlist.split(",") if entry.strip()}
    if config["base_url"] and endpoint_for(config, kind) not in allowed:
        raise HTTPException(422, "服务地址不在部署允许列表中；请由部署方允许精确的模型请求端点")


def effective_snapshot(stored: dict, settings: Settings) -> dict:
    snapshot = {kind: effective_configuration(stored, settings, kind)[0] for kind in KINDS}
    for kind, config in snapshot.items():
        validate_endpoint_url(config, kind)
    return snapshot


def record_effective_versions(settings: Settings, snapshots: list[tuple[int, dict]]) -> list[str]:
    """Commit safe snapshots on a short owned connection before any model network call.

    The borrowed caller connection may already hold an unrelated transaction.
    Configuration values identify a version; secret presence, bytes and hashes do not.
    """
    if not snapshots:
        return []
    versions = [hashlib.sha256(json.dumps(configuration, sort_keys=True, ensure_ascii=False,
                                          separators=(",", ":")).encode()).hexdigest()
                for _revision, configuration in snapshots]
    unique_rows: dict[str, tuple[str, Jsonb, int]] = {}
    for (revision, configuration), version in zip(snapshots, versions):
        if version not in unique_rows:
            unique_rows[version] = (version, Jsonb(configuration), revision)
    with connect(settings) as history_db:
        with history_db.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO model_effective_versions(version,configuration,database_revision) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                list(unique_rows.values()),
            )
    return versions


def settings_projection(stored: dict, settings: Settings) -> dict:
    snapshot = effective_snapshot(stored, settings)
    version = record_effective_versions(settings, [(stored["revision"], snapshot)])[0]
    result = {"revision": stored["revision"], "effective_version": version}
    for kind in KINDS:
        values, sources = effective_configuration(stored, settings, kind)
        result[kind] = {
            **values, "sources": sources,
            "has_api_key": bool(getattr(settings, f"{kind}_api_key").get_secret_value()) if sources["api_key"] == "env" else bool(stored[f"{kind}_key"]),
            "provider": urlsplit(values["base_url"]).netloc if values["base_url"] else "未配置",
            "retention": settings.model_provider_retention,
            "outbound_content": "待索引文本、语义检索问题" if kind == "embedding" else "当前问题、已授权证据和必要历史",
        }
    return result


def resolve_secret(stored: dict, settings: Settings, kind: str) -> str:
    environment = getattr(settings, f"{kind}_api_key")
    if environment is not None:
        return environment.get_secret_value()
    encrypted = stored[f"{kind}_key"]
    if not encrypted:
        return ""
    try:
        return cipher(settings).decrypt(bytes(encrypted)).decode()
    except InvalidToken:
        raise HTTPException(503, "模型密钥无法解密；请核对部署加密配置或重新保存密钥") from None


@router.get("")
def get_settings(request: Request, db: Db, _user: Identity = Depends(require_permission("settings:read"))):
    result = settings_projection(load_stored(db), request.app.state.settings)
    active = db.execute("SELECT active_embedding_profile FROM knowledge_bases WHERE id='default'").fetchone()
    result["active_embedding_profile"] = active["active_embedding_profile"] if active else None
    return result


@router.put("")
def save_settings(body: SettingsUpdate, request: Request, db: Db,
                  user: Identity = Depends(require_permission("settings:update"))):
    settings = request.app.state.settings
    stored = load_stored(db, lock=True)
    if body.expected_revision != stored["revision"]:
        raise HTTPException(409, "设置已被更新，请重新加载后保存")
    for kind in KINDS:
        update = getattr(body, kind)
        if update is None:
            continue
        values, sources = effective_configuration(stored, settings, kind)
        for field in update.model_fields_set - {"api_key"}:
            if field not in DEFAULTS[kind] or getattr(update, field) is None:
                raise HTTPException(422, "模型配置字段不合法")
            if sources[field] == "env":
                raise HTTPException(409, "字段由环境配置锁定，不能在设置页修改")
            stored[kind][field] = getattr(update, field)
        secret = update.api_key
        if secret.operation != "keep":
            if sources["api_key"] == "env":
                raise HTTPException(409, "密钥由环境配置锁定，不能在设置页修改")
            stored[f"{kind}_key"] = cipher(settings).encrypt(secret.value.get_secret_value().encode()) if secret.operation == "replace" else None
    for kind in KINDS:
        values, _sources = effective_configuration(stored, settings, kind)
        validate_endpoint(values, settings, kind)
    # Runtime owns compatibility with published index profiles, shared by save and calls.
    from .models import ensure_embedding_compatible
    ensure_embedding_compatible(db, effective_configuration(stored, settings, "embedding")[0])
    revision = stored["revision"] + 1
    db.execute("UPDATE model_settings SET revision=%s,embedding=%s,chat=%s,embedding_key=%s,chat_key=%s WHERE singleton=true",
               (revision, Jsonb(stored["embedding"]), Jsonb(stored["chat"]), stored["embedding_key"], stored["chat_key"]))
    history = {kind: effective_configuration(stored, settings, kind)[0] for kind in KINDS}
    db.execute("INSERT INTO model_settings_history(revision,actor_id,configuration) VALUES (%s,%s,%s)",
               (revision, user.id, Jsonb(history)))
    db.commit()
    stored["revision"] = revision
    return settings_projection(stored, settings)


class ConnectionTest(BaseModel):
    kind: Literal["embedding", "chat"]
    texts: list[str] = Field(default_factory=lambda: ["模型连接验证。"], min_length=1, max_length=8)


@router.post("/test")
def test_connection(body: ConnectionTest, request: Request, db: Db,
                    _user: Identity = Depends(require_permission("settings:test"))):
    from .models import ModelError, ModelRuntime
    runtime = None
    try:
        runtime = ModelRuntime(db, request.app.state.settings)
        if body.kind == "embedding":
            result = runtime.embed(body.texts)
            return {"status": "ok", "dimension": len(result.vectors[0]), "count": len(result.vectors), "receipt": result.receipt}
        events = list(runtime.stream_chat([{"role": "user", "content": "请回复连接成功。"}]))
        return {"status": "ok", "receipt": events[-1].receipt}
    except ModelError as exc:
        return JSONResponse(status_code=exc.status_code, content={
            "code": exc.code, "detail": exc.detail, "request_id": request.state.request_id,
            "effective_version": runtime.effective_version if runtime else None,
        })


@router.get("/history")
def settings_history(request: Request, db: Db, _user: Identity = Depends(require_permission("settings:read"))):
    settings = request.app.state.settings
    stored = load_stored(db)
    current = (stored["revision"], effective_snapshot(stored, settings))
    rows = db.execute("SELECT revision,actor_id,configuration,created_at FROM model_settings_history ORDER BY revision DESC LIMIT 100").fetchall()
    versions = record_effective_versions(settings, [current, *[(row["revision"], row["configuration"]) for row in rows]])
    for row, version in zip(rows, versions[1:]):
        row["effective_version"] = version
    effective_versions = db.execute("SELECT version,configuration,database_revision,created_at FROM model_effective_versions ORDER BY created_at DESC,version LIMIT 100").fetchall()
    return {"items": rows, "effective_version": versions[0], "effective_versions": effective_versions}
