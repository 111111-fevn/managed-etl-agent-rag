"""OpenAI-compatible model calls, safe receipts and embedding compatibility."""
import hashlib
import json
import math
from collections.abc import Iterator
from dataclasses import dataclass
from time import monotonic
from uuid import uuid4

import httpx
from fastapi import HTTPException
from psycopg import Connection

from .config import Settings
from .model_settings import effective_snapshot, endpoint_for, load_stored, record_effective_versions, resolve_secret, validate_endpoint


class ModelError(Exception):
    def __init__(self, code: str, detail: str, status_code: int = 503):
        super().__init__(detail)
        self.code, self.detail, self.status_code = code, detail, status_code


@dataclass(frozen=True)
class ModelReceipt:
    request_id: str
    provider_request_id: str | None
    kind: str
    endpoint: str
    requested_model: str
    reported_model: str | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    usage_source: str
    elapsed_ms: int
    effective_version: str
    finish_reason: str | None = None
    cost: float | None = None
    outcome: str = "succeeded"


@dataclass(frozen=True)
class EmbeddingResult:
    vectors: list[list[float]]
    receipt: ModelReceipt


@dataclass(frozen=True)
class ChatEvent:
    kind: str
    delta: str = ""
    receipt: ModelReceipt | None = None


def provider_status(response: httpx.Response):
    status = response.status_code
    if status == 200:
        return
    errors = {
        401: ("model_unauthorized", "模型认证失败，请检查模型密钥", 503),
        403: ("model_unauthorized", "模型服务拒绝授权，请检查供应商权限", 503),
        429: ("model_rate_limited", "模型服务限流，请稍后手动重试", 503),
        413: ("model_input_too_large", "输入超过模型服务限制，请减少文本或调整分块", 413),
    }
    if 300 <= status < 400:
        raise ModelError("model_redirect_rejected", "模型服务返回重定向；请配置允许列表中的最终端点")
    code, detail, local_status = errors.get(status, ("model_provider_error", "模型服务请求失败，请核对服务配置和状态", 503))
    raise ModelError(code, detail, local_status)


class ModelRuntime:
    """An instance freezes one effective revision for profile and all its calls.

    Document and query callers share profile('embedding') and embed(texts).
    No provider retry or receipt lookup is performed.
    """

    supports_deadline = True

    def __init__(self, db: Connection, settings: Settings, *, allow_embedding_reindex=False, task_id=None,
                 embedding_profile=None):
        self.db, self.settings = db, settings
        self.allow_embedding_reindex, self.reindex_task_id = allow_embedding_reindex, task_id
        self.last_chat_receipt: ModelReceipt | None = None
        self._chat_response: httpx.Response | None = None
        self._chat_cancelled = False
        self._stored = load_stored(db)
        self.revision = self._stored["revision"]
        try:
            self._profiles = effective_snapshot(self._stored, settings)
            if embedding_profile is None:
                row = db.execute("SELECT active_embedding_profile FROM knowledge_bases WHERE id='default'").fetchone()
                embedding_profile = row["active_embedding_profile"] if row else None
            if embedding_profile is not None:
                for field in ("base_url", "model", "dimension"):
                    environment = getattr(settings, f"embedding_{field}")
                    if environment is not None and embedding_profile.get(field) != environment:
                        raise HTTPException(409, "活动代次与环境锁定的 Embedding 配置冲突")
                self._profiles["embedding"] = {**self._profiles["embedding"], **embedding_profile}
        except HTTPException as exc:
            raise ModelError("model_configuration_rejected", str(exc.detail), exc.status_code) from None
        self.effective_version = record_effective_versions(settings, [(self.revision, self._profiles)])[0]

    def profile(self, kind: str = "embedding") -> dict:
        config = self._profiles[kind]
        if not config["base_url"] or not config["model"] or (kind == "embedding" and not config["dimension"]):
            raise ModelError("model_not_configured", "请先配置模型地址、名称及 Embedding 维度")
        try:
            validate_endpoint(config, self.settings, kind)
            if kind == "embedding":
                if self.allow_embedding_reindex:
                    ensure_embedding_task_profile(self.db, config, self.reindex_task_id)
                else:
                    ensure_active_embedding_compatible(self.db, config)
        except HTTPException as exc:
            raise ModelError("model_configuration_rejected", str(exc.detail), exc.status_code) from None
        return dict(config)

    def _client(self, kind: str, remaining: float | None = None) -> httpx.Client:
        if remaining is not None and remaining <= 0:
            raise ModelError("model_timeout", "模型请求超时：剩余时间已耗尽，未发送请求", 504)
        configured_timeout = self._profiles[kind]["timeout"]
        timeout = configured_timeout if remaining is None else min(configured_timeout, remaining)
        try:
            secret = resolve_secret(self._stored, self.settings, kind)
        except HTTPException as exc:
            raise ModelError("model_secret_unavailable", str(exc.detail)) from None
        return httpx.Client(timeout=timeout, follow_redirects=False,
                            trust_env=False, headers={"Authorization": f"Bearer {secret}"} if secret else {})

    def _receipt(self, kind: str, config: dict, response: httpx.Response, started: float,
                 payload: dict, finish_reason: str | None = None, *, request_id: str | None = None,
                 outcome: str = "succeeded") -> ModelReceipt:
        usage = payload.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        tokens = {key: value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
                  for key, value in usage.items()}
        return ModelReceipt(
            request_id=request_id or str(uuid4()), provider_request_id=response.headers.get("x-request-id"),
            kind=kind, endpoint=endpoint_for(config, kind), requested_model=config["model"],
            reported_model=payload.get("model") if isinstance(payload.get("model"), str) else None,
            input_tokens=tokens.get("prompt_tokens"), output_tokens=tokens.get("completion_tokens"),
            total_tokens=tokens.get("total_tokens"),
            usage_source="provider" if any(value is not None for value in tokens.values()) else "unknown", elapsed_ms=round((monotonic() - started) * 1000),
            effective_version=self.effective_version, finish_reason=finish_reason, outcome=outcome,
        )

    def _check_deadline(self, started: float, remaining: float | None):
        if remaining is not None and monotonic() - started >= remaining:
            raise ModelError("model_timeout", "模型请求超时：总时间预算已耗尽，未自动重试", 504)

    def embed(self, texts: list[str], *, remaining: float | None = None) -> EmbeddingResult:
        config = self.profile()
        started = monotonic()
        try:
            with self._client("embedding", remaining) as client:
                response = client.post(endpoint_for(config, "embedding"), json={"model": config["model"], "input": texts})
            provider_status(response)
            self._check_deadline(started, remaining)
            payload = response.json()
            data = sorted(payload["data"], key=lambda row: row["index"])
            if [row["index"] for row in data] != list(range(len(texts))):
                raise ValueError("embedding indices")
            vectors = [row["embedding"] for row in data]
            if any(len(vector) != config["dimension"] for vector in vectors):
                raise ModelError("model_dimension_mismatch", "返回向量维度与配置不符，请核对 Embedding 模型及维度")
            if any(not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
                   for vector in vectors for value in vector):
                raise ValueError("non-finite embedding")
            return EmbeddingResult(vectors, self._receipt("embedding", config, response, started, payload))
        except httpx.TimeoutException:
            raise ModelError("model_timeout", "模型请求超时；未自动重试，请核对服务后手动重试", 504) from None
        except httpx.HTTPError:
            raise ModelError("model_unreachable", "无法连接模型服务，请核对端点和服务状态") from None
        except (ValueError, KeyError, TypeError):
            raise ModelError("model_invalid_response", "模型返回格式不合法，请确认服务兼容 OpenAI 协议") from None

    def cancel_chat(self) -> None:
        """Best-effort interruption of the current response, including a blocked body read."""
        self._chat_cancelled = True
        if self._chat_response is not None:
            self._chat_response.close()

    def stream_chat(self, messages: list[dict[str, str]], *, remaining: float | None = None) -> Iterator[ChatEvent]:
        self.last_chat_receipt = None
        config = self.profile("chat")
        started = monotonic()
        payload: dict = {}
        finish_reason = None
        completed = False
        succeeded = False
        request_id = str(uuid4())
        response = None
        try:
            with self._client("chat", remaining) as client:
                with client.stream("POST", endpoint_for(config, "chat"), json={
                    "model": config["model"], "messages": messages, "stream": True,
                    "stream_options": {"include_usage": True},
                }) as response:
                    self._chat_response = response
                    if self._chat_cancelled:
                        return
                    provider_status(response)
                    self.last_chat_receipt = self._receipt("chat", config, response, started, payload,
                                                           request_id=request_id, outcome="incomplete")
                    for line in response.iter_lines():
                        if self._chat_cancelled:
                            return
                        self._check_deadline(started, remaining)
                        if not line or line.startswith(":"):
                            continue
                        if not line.startswith("data:"):
                            raise ValueError("invalid SSE")
                        data = line[5:].strip()
                        if data == "[DONE]":
                            completed = True
                            break
                        event = json.loads(data)
                        if not isinstance(event, dict):
                            raise ValueError("invalid chat event")
                        if "error" in event:
                            raise ModelError("model_provider_error", "模型流返回服务错误，请核对供应商状态")
                        if event.get("model"):
                            payload["model"] = event["model"]
                        if event.get("usage"):
                            payload["usage"] = event["usage"]
                        self.last_chat_receipt = self._receipt("chat", config, response, started, payload, finish_reason,
                                                               request_id=request_id, outcome="incomplete")
                        choices = event["choices"]
                        if not isinstance(choices, list) or len(choices) > 1:
                            raise ValueError("invalid choices")
                        if choices:
                            choice = choices[0]
                            if not isinstance(choice, dict) or not isinstance(choice["delta"], dict):
                                raise ValueError("invalid chat choice")
                            reason = choice.get("finish_reason")
                            if reason is not None:
                                if not isinstance(reason, str) or reason not in {"stop", "length", "tool_calls", "content_filter", "function_call"}:
                                    raise ValueError("invalid finish reason")
                                finish_reason = reason
                            delta = choice["delta"].get("content")
                            if delta is not None:
                                if not isinstance(delta, str):
                                    raise ValueError("invalid delta")
                                yield ChatEvent("delta", delta=delta)
                    if not completed or finish_reason is None:
                        raise ValueError("incomplete SSE")
                    succeeded = True
                    self.last_chat_receipt = self._receipt("chat", config, response, started, payload, finish_reason,
                                                           request_id=request_id)
                    yield ChatEvent("receipt", receipt=self.last_chat_receipt)
        except httpx.TimeoutException:
            raise ModelError("model_timeout", "模型请求超时；未自动重试，请核对服务后手动重试", 504) from None
        except httpx.HTTPError:
            raise ModelError("model_unreachable", "模型连接中断，请核对端点和服务状态") from None
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            raise ModelError("model_invalid_response", "模型流格式不合法或提前结束，请确认服务兼容 OpenAI SSE 协议") from None
        finally:
            self._chat_response = None
            if response is not None:
                self.last_chat_receipt = self._receipt("chat", config, response, started, payload, finish_reason,
                                                       request_id=request_id, outcome="succeeded" if succeeded else "incomplete")


def embedding_profile_fingerprint(config: dict) -> str:
    profile = [endpoint_for(config, "embedding"), config["model"], config["dimension"]]
    return hashlib.sha256(json.dumps(profile, separators=(",", ":")).encode()).hexdigest()


def get_published_embedding_profiles(db: Connection) -> set[str]:
    """Active content and unresolved imports constrain incompatible configuration changes."""
    rows = db.execute("""SELECT b.active_embedding_profile,
            split_part(s.manifest#>>'{index_options,vector,scheme,document_role,encoder_id}', ':', 2) AS profile_fingerprint
        FROM knowledge_bases b JOIN retrieval.snapshots s
        ON s.knowledge_base_id=b.id AND s.snapshot_id=b.active_snapshot_id
        WHERE s.manifest#>>'{index_options,vector,scheme,document_role,encoder_id}' IS NOT NULL""").fetchall()
    profiles = {embedding_profile_fingerprint(row["active_embedding_profile"])
                if row["active_embedding_profile"] else row["profile_fingerprint"] for row in rows}
    profiles.update(_pending_embedding_profiles(db))
    return profiles


def ensure_active_embedding_compatible(db: Connection, config: dict):
    active = db.execute("""SELECT b.active_embedding_profile,
        split_part(s.manifest#>>'{index_options,vector,scheme,document_role,encoder_id}', ':', 2) AS profile_fingerprint
        FROM knowledge_bases b LEFT JOIN retrieval.snapshots s
        ON s.knowledge_base_id=b.id AND s.snapshot_id=b.active_snapshot_id WHERE b.id='default'""").fetchone()
    fingerprint = (embedding_profile_fingerprint(active["active_embedding_profile"])
                   if active and active["active_embedding_profile"] else
                   active["profile_fingerprint"] if active else None)
    if fingerprint and fingerprint != embedding_profile_fingerprint(config):
        raise HTTPException(409, "Embedding 与当前活动索引不兼容")


def _pending_embedding_profiles(db: Connection) -> set[str]:
    rows = db.execute("""SELECT profile_fingerprint FROM knowledge_import_tasks
        WHERE status NOT IN ('ready','failed','cancelled') OR error_code='embedding_unknown'
          OR (checkpoint->>'embedding_request_started'='true' AND checkpoint->>'embedding' IS DISTINCT FROM 'true')""").fetchall()
    return {row["profile_fingerprint"] for row in rows}


def _has_live_reindex_lease(db: Connection, config: dict, task_id: str | None) -> bool:
    if not task_id:
        return False
    row = db.execute("""SELECT profile_fingerprint,status,checkpoint->>'rebuild_base_snapshot_id' AS rebuild_base,
        lease_expires_at>now() AS live,cancel_requested FROM knowledge_import_tasks WHERE id=%s""", (task_id,)).fetchone()
    return bool(
        row
        and row["profile_fingerprint"] == embedding_profile_fingerprint(config)
        and row["rebuild_base"]
        and row["status"] in ("queued", "parsing", "embedding", "indexing")
        and row["live"]
        and not row["cancel_requested"]
    )


def ensure_embedding_task_profile(db: Connection, config: dict, task_id: str | None):
    if not task_id:
        raise HTTPException(409, "缺少重建任务绑定")
    if not _has_live_reindex_lease(db, config, task_id):
        raise HTTPException(409, "重建任务配置或租约已失效")


def ensure_embedding_compatible(db: Connection, config: dict, *, allow_reindex=False, task_id=None):
    published = get_published_embedding_profiles(db)
    fingerprint = embedding_profile_fingerprint(config)
    if not published or all(profile == fingerprint for profile in published):
        return
    if allow_reindex and _has_live_reindex_lease(db, config, task_id):
        return
    raise HTTPException(409, "Embedding 与已发布索引或待完成导入不兼容；请创建新代次重建并原子切换")
