from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(repr=False)
    jwt_secret: SecretStr = Field(min_length=32)
    jwt_issuer: str = "knowledge-platform"
    access_token_minutes: int = Field(default=480, gt=0)
    database_connect_timeout: int = Field(default=5, gt=0)
    embedding_base_url: str | None = None
    embedding_api_key: SecretStr | None = None
    embedding_model: str | None = None
    embedding_dimension: int | None = Field(default=None, gt=0)
    embedding_timeout: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    chat_base_url: str | None = None
    chat_api_key: SecretStr | None = None
    chat_model: str | None = None
    chat_timeout: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    model_endpoint_allowlist: str = ""
    model_request_timeout: float = Field(default=30, gt=0, allow_inf_nan=False)
    model_settings_encryption_key: SecretStr | None = None
    model_provider_retention: str = "未知；部署方需确认服务商的数据保留策略"
    knowledge_tokenizer_path: str = ".local/models/bge-m3/tokenizer.json"
    knowledge_upload_bytes: int = Field(default=1048576, gt=0)
    knowledge_batch_upload_bytes: int = Field(default=16777216, gt=0)
    knowledge_pdf_ocr: str = "local"
    knowledge_pdf_ocr_language: Literal["ch"] = "ch"
    knowledge_max_chunks: int = Field(default=256, gt=0)
    knowledge_task_seconds: int = Field(default=600, gt=0)
    knowledge_lease_seconds: int = Field(default=180, gt=0)
    knowledge_heartbeat_seconds: int = Field(default=30, gt=0)
    knowledge_max_attempts: int = Field(default=3, gt=0)
    # Bounded backoff after a failed execution; the last value repeats for later attempts.
    knowledge_retry_backoff_seconds: tuple[Annotated[int, Field(gt=0)], ...] = Field(default=(5, 15), min_length=1)
    knowledge_deployment_revision: str = "deployment:bge-m3-local-v1"
    chat_turn_seconds: int = Field(default=180, gt=0)
    chat_route_top_k: int = Field(default=50, gt=0)
    chat_final_top_k: int = Field(default=8, gt=0)
    chat_retrieval_timeout: int = Field(default=30, gt=0)
    chat_max_evidence: int = Field(default=6, gt=0)
    chat_max_prompt_tokens: int = Field(default=2048, gt=0)
    analytics_batch_size: int = Field(default=100, gt=0, le=1000)
    analytics_poll_seconds: float = Field(default=2, gt=0, le=30)
    # Managed ETL-Agent multi-tenant knowledge integration
    managed_knowledge_token: SecretStr | None = None
    managed_knowledge_storage: Literal["postgres", "memory"] = "postgres"
    rerank_base_url: str | None = None
    rerank_api_key: SecretStr | None = None
    rerank_model: str | None = None
    rerank_timeout: float = Field(default=15.0, gt=0, allow_inf_nan=False)

    @field_validator("managed_knowledge_token", mode="after")
    @classmethod
    def _validate_managed_token_length(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value()) < 32:
            raise ValueError("managed_knowledge_token must be at least 32 characters")
        return value

    @field_validator(
        "embedding_base_url",
        "embedding_api_key",
        "embedding_model",
        "embedding_dimension",
        "embedding_timeout",
        "chat_base_url",
        "chat_api_key",
        "chat_model",
        "chat_timeout",
        "model_settings_encryption_key",
        "managed_knowledge_token",
        "rerank_base_url",
        "rerank_api_key",
        "rerank_model",
        mode="before",
    )
    @classmethod
    def _empty_string_to_none(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped if stripped else None
        if isinstance(value, SecretStr):
            stripped = value.get_secret_value().strip()
            return SecretStr(stripped) if stripped else None
        return value
