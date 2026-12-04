"""Real PostgreSQL checks for prepared-only history queue delivery."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.incremental_history import HistoryBuild
from app.outbox_publisher import dispatch_history_once


def main():
    from app import incremental_history  # register metadata
    import os
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    from uuid import uuid4
    schema = "history_queue_" + uuid4().hex[:16]
    with engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    engine = engine.execution_options(schema_translate_map={None: schema})
    try:
        with engine.begin() as connection:
            HistoryBuild.__table__.create(connection)
        factory = sessionmaker(engine, expire_on_commit=False)
        now = datetime.now(timezone.utc)
        with factory.begin() as db:
            db.add_all([
                HistoryBuild(command_id="prepared-once", run_id="run-1", phase="prepared",
                    inputs={}, result={"publication_eligible": False}, reason=None, updated_at=now),
                HistoryBuild(command_id="running-not-takeover", run_id="run-2", phase="running",
                    inputs={}, result={"publication_eligible": False}, reason=None, updated_at=now),
            ])
        broker = Mock()
        assert dispatch_history_once(factory, broker, now) == 1
        broker.apply_async.assert_called_once_with(args=["prepared-once"], queue="managed_history")
        with factory() as db:
            prepared = db.get(HistoryBuild, "prepared-once")
            running = db.get(HistoryBuild, "running-not-takeover")
            assert prepared.phase == "prepared"
            assert prepared.result["publication_eligible"] is False
            assert datetime.fromisoformat(prepared.result["wake_at"]) == now + timedelta(seconds=15)
            assert running.phase == "running"
        broker.reset_mock()
        assert dispatch_history_once(factory, broker, now + timedelta(seconds=1)) == 0
        broker.apply_async.assert_not_called()
        assert dispatch_history_once(factory, broker, now + timedelta(seconds=16)) == 1
        broker.apply_async.assert_called_once_with(args=["prepared-once"], queue="managed_history")
        print("history_queue_prepared_only,wake_deadline,repeat_delivery,non_takeover PASS")
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        engine.dispose()


if __name__ == "__main__":
    main()
