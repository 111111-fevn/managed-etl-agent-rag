"""Real Celery Beat transport dedicated to preparation intents, no executor import."""
import os
from celery import Celery
from celery.signals import worker_process_init
from sqlalchemy.exc import OperationalError
from .db import engine

queue = os.environ.get('CELERY_SCHEDULE_QUEUE', 'preparation_schedules')
celery = Celery('etl_preparations', broker=os.environ['REDIS_URL'])
celery.conf.update(task_serializer='json', accept_content=['json'], task_ignore_result=True,
    task_acks_late=True, task_reject_on_worker_lost=True, worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True, task_default_queue=queue,
    beat_schedule={'prepare-independent-occurrences': {'task': 'etl.prepare_schedules',
        'schedule': 5.0, 'options': {'queue': queue}}})


@worker_process_init.connect
def dispose_inherited_pool(**kwargs):
    engine.dispose(close=False)


@celery.task(name='etl.prepare_schedules', autoretry_for=(OperationalError,), retry_backoff=True, max_retries=None)
def prepare_schedules():
    from . import main  # Register metadata; no lifespan startup or bootstrap.
    from .connector_policy import ResourcePolicy
    from .managed_secrets import SecretProvider
    from .db import Session
    from .schedules import dispatch_due
    return dispatch_due(Session, ResourcePolicy(), SecretProvider())
