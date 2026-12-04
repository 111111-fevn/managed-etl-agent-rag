"""Startup settings reject budgets that cannot bound an execution."""
import pytest
from pydantic import ValidationError
from knowledge_platform.config import Settings


@pytest.mark.parametrize('name,value', [
    ('knowledge_retry_backoff_seconds', ()),
    ('knowledge_retry_backoff_seconds', (-1, 5)),
    ('knowledge_retry_backoff_seconds', (0,)),
    *[(name, value) for name in ('embedding_timeout', 'chat_timeout', 'model_request_timeout')
      for value in (float('inf'), float('-inf'), float('nan'))],
])
def test_startup_rejects_unbounded_model_and_retry_budgets(name, value):
    with pytest.raises(ValidationError):
        Settings(database_url='unused', jwt_secret='x' * 32, _env_file=None, **{name: value})


def test_startup_accepts_positive_finite_budgets():
    settings = Settings(database_url='unused', jwt_secret='x' * 32, _env_file=None,
                        knowledge_retry_backoff_seconds=(1, 5), embedding_timeout=1.5,
                        chat_timeout=2.5, model_request_timeout=3)
    assert settings.knowledge_retry_backoff_seconds == (1, 5)
