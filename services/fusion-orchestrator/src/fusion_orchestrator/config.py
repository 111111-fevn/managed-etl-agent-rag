"""Configuration for the Fusion Orchestrator service."""
from __future__ import annotations

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    etl_base_url: str = "http://127.0.0.1:8000"
    rag_base_url: str = "http://127.0.0.1:18000"
    managed_knowledge_token: SecretStr = Field(..., min_length=32)
    http_timeout_seconds: float = Field(default=60.0, gt=0)

    fusion_sync_state_path: str = ".runtime/fusion_sync_state.json"
    fusion_sync_lookback_seconds: int = Field(default=5, ge=0, le=300)
    fusion_glossary_dir: str = "config/glossaries"
    fusion_eval_reports_dir: str = "../../evals/reports"
    fusion_default_top_k: int = Field(default=8, ge=1, le=12)
    fusion_repair_top_k: int = Field(default=10, ge=1, le=12)
    fusion_max_refs: int = Field(default=12, ge=1, le=12)
    fusion_max_content_chars: int = Field(default=1800, ge=200, le=2000)
    fusion_rag_fail_open_on_timeout: bool = True
    fusion_category_balance_enabled: bool = True

    # Short-TTL permission verification cache (0 disables caching; keys hash session token with SHA-256)
    fusion_auth_cache_ttl_seconds: float = Field(default=10.0, ge=0.0, le=300.0)
    fusion_auth_cache_max_entries: int = Field(default=512, ge=16, le=10000)

    # Optional Langfuse observability (non-blocking if disabled or unreachable)
    langfuse_enabled: bool = False
    langfuse_host: str = "http://127.0.0.1:13000"
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
