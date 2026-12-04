"""Fail-Open Langfuse Agent Tracer adapter (zero secrets, zero blocking on outage)."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
from time import perf_counter
from typing import Any, Iterator
from uuid import uuid4

from .config import Settings
from .contract import contains_secret_pattern

logger = logging.getLogger(__name__)


def _sanitize_value(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "<truncated>"
    if isinstance(value, str):
        if contains_secret_pattern(value):
            return "<redacted_secret_pattern>"
        return value[:1000]
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_low = str(k).lower()
            if any(bad in key_low for bad in ("cookie", "password", "token", "secret", "api_key", "authorization")):
                sanitized[str(k)] = "<redacted>"
            else:
                sanitized[str(k)] = _sanitize_value(v, depth + 1)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, depth + 1) for item in value[:32]]
    return value


@dataclass
class SpanRecord:
    name: str
    started_at: str
    ended_at: str | None = None
    duration_ms: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)


class _SpanBuilder:
    def __init__(self, name: str):
        self.name = name
        self.metadata: dict[str, Any] = {}
        self.output: dict[str, Any] = {}


class AgentTraceSession:
    """One sanitized Agent turn trace with timed nested spans; flushes on shutdown."""

    def __init__(
        self,
        *,
        tracer: "LangfuseTracer",
        name: str,
        tenant_id: str,
        project_id: str,
        actor_username: str | None = None,
        metadata: dict[str, Any] | None = None,
    ):
        self.tracer = tracer
        self.trace_id = str(uuid4())
        self.name = name
        self.tenant_id = tenant_id
        self.project_id = project_id
        self.actor_username = actor_username
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.metadata = _sanitize_value(metadata or {})
        self.spans: list[SpanRecord] = []
        self._lf_trace = tracer._start_sdk_trace(
            trace_id=self.trace_id,
            name=name,
            user_id=actor_username,
            session_id=f"{tenant_id}:{project_id}",
            metadata={"tenant_id": tenant_id, "project_id": project_id, **self.metadata},
        )

    @contextmanager
    def span_context(self, name: str) -> Iterator[_SpanBuilder]:
        builder = _SpanBuilder(name)
        start_dt = datetime.now(timezone.utc)
        t0 = perf_counter()
        lf_span = None
        if self._lf_trace is not None:
            try:
                lf_span = self._lf_trace.span(name=name, start_time=start_dt)
            except Exception:
                lf_span = None
        try:
            yield builder
        finally:
            end_dt = datetime.now(timezone.utc)
            duration_ms = round((perf_counter() - t0) * 1000.0, 2)
            safe_meta = _sanitize_value(builder.metadata)
            safe_out = _sanitize_value(builder.output)
            self.spans.append(
                SpanRecord(
                    name=builder.name,
                    started_at=start_dt.isoformat(),
                    ended_at=end_dt.isoformat(),
                    duration_ms=duration_ms,
                    metadata=safe_meta,
                    output=safe_out,
                )
            )
            if lf_span is not None:
                try:
                    if hasattr(lf_span, "end"):
                        lf_span.end(
                            name=builder.name,
                            end_time=end_dt,
                            metadata=safe_meta,
                            output=safe_out,
                        )
                except Exception:
                    pass

    def record_span(
        self,
        name: str,
        *,
        metadata: dict[str, Any] | None = None,
        output: dict[str, Any] | None = None,
        duration_ms: float = 0.0,
    ) -> None:
        end_dt = datetime.now(timezone.utc)
        dur = max(0.0, round(float(duration_ms), 2))
        start_dt = end_dt - timedelta(milliseconds=dur) if dur > 0.0 else end_dt
        safe_meta = _sanitize_value(metadata or {})
        safe_out = _sanitize_value(output or {})
        self.spans.append(
            SpanRecord(
                name=name,
                started_at=start_dt.isoformat(),
                ended_at=end_dt.isoformat(),
                duration_ms=dur,
                metadata=safe_meta,
                output=safe_out,
            )
        )
        if self._lf_trace is not None:
            try:
                span = self._lf_trace.span(name=name, start_time=start_dt, metadata=safe_meta, output=safe_out)
                if hasattr(span, "end"):
                    span.end(end_time=end_dt)
            except Exception:
                pass

    def finish(self, *, output: dict[str, Any] | None = None, scores: dict[str, float] | None = None) -> dict[str, Any]:
        safe_out = _sanitize_value(output or {})
        if self._lf_trace is not None:
            try:
                if hasattr(self._lf_trace, "update"):
                    self._lf_trace.update(output=safe_out)
                for score_name, score_val in (scores or {}).items():
                    if hasattr(self._lf_trace, "score"):
                        self._lf_trace.score(name=score_name, value=float(score_val))
            except Exception as exc:
                logger.warning("Langfuse trace finish failed (fail-open): %s", exc)
        return {
            "trace_id": self.trace_id,
            "langfuse_enabled": self.tracer.active,
            "spans": [s.name for s in self.spans],
        }


class LangfuseTracer:
    """Optional Langfuse v2 wrapper: strictly disabled when LANGFUSE_ENABLED=false or keys missing."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client = None
        self.active = False
        if (
            settings.langfuse_enabled
            and settings.langfuse_public_key
            and settings.langfuse_secret_key is not None
            and settings.langfuse_secret_key.get_secret_value().strip()
        ):
            try:
                from langfuse import Langfuse  # type: ignore

                self._client = Langfuse(
                    public_key=settings.langfuse_public_key,
                    secret_key=settings.langfuse_secret_key.get_secret_value(),
                    host=settings.langfuse_host,
                    max_retries=1,
                    timeout=3,
                )
                self.active = True
            except Exception as exc:
                logger.warning("Langfuse SDK initialization failed (fail-open): %s", exc)
                self._client = None
                self.active = False

    def _start_sdk_trace(
        self,
        *,
        trace_id: str,
        name: str,
        user_id: str | None,
        session_id: str,
        metadata: dict[str, Any],
    ):
        if not self.active or self._client is None:
            return None
        try:
            return self._client.trace(
                id=trace_id,
                name=name,
                user_id=user_id,
                session_id=session_id,
                metadata=metadata,
            )
        except Exception as exc:
            logger.warning("Langfuse trace start failed (fail-open): %s", exc)
            return None

    def start_trace(
        self,
        name: str,
        *,
        tenant_id: str,
        project_id: str,
        actor_username: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AgentTraceSession:
        return AgentTraceSession(
            tracer=self,
            name=name,
            tenant_id=tenant_id,
            project_id=project_id,
            actor_username=actor_username,
            metadata=metadata,
        )

    def flush(self) -> None:
        if self._client is not None:
            try:
                self._client.flush()
            except Exception as exc:
                logger.warning("Langfuse flush failed (fail-open): %s", exc)
