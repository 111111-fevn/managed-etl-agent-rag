FROM python:3.12-slim

ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL}

RUN useradd --create-home --uid 10001 appuser

WORKDIR /app

# Build context is ./services so shared knowledge_contract_common.py is packaged as the single source of truth.
COPY fusion-orchestrator/pyproject.toml ./
RUN mkdir -p src/fusion_orchestrator /run/fusion \
    && touch src/fusion_orchestrator/__init__.py \
    && pip install --no-cache-dir -e ".[observability]"

COPY --chown=appuser:appuser knowledge_contract_common.py ./knowledge_contract_common.py
COPY --chown=appuser:appuser fusion-orchestrator/src ./src
COPY --chown=appuser:appuser fusion-orchestrator/config ./config
RUN pip install --no-cache-dir --no-deps -e . \
    && chown -R appuser:appuser /app /run/fusion

USER appuser

EXPOSE 8100

CMD ["uvicorn", "fusion_orchestrator.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8100"]
