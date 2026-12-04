"""PostgreSQL LangGraph saver. Each operation owns its DB session (graph uses threads)."""
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple, WRITES_IDX_MAP
from sqlalchemy import String, LargeBinary, Integer, select
from sqlalchemy.orm import Mapped, mapped_column, Session

from .db import Base


class DesignCheckpoint(Base):
    __tablename__ = 'design_checkpoints'
    thread_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(200), primary_key=True)
    checkpoint_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    parent_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    kind: Mapped[str] = mapped_column(String(32))
    content: Mapped[bytes] = mapped_column(LargeBinary)
    metadata_kind: Mapped[str] = mapped_column(String(32))
    metadata_content: Mapped[bytes] = mapped_column(LargeBinary)


class DesignWrite(Base):
    __tablename__ = 'design_checkpoint_writes'
    thread_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(200), primary_key=True)
    checkpoint_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    index: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(32))
    content: Mapped[bytes] = mapped_column(LargeBinary)


class PostgresDesignSaver(BaseCheckpointSaver):
    def __init__(self, engine, thread_id):
        super().__init__()
        self.engine, self.thread_id = engine, thread_id

    def scope(self, config):
        scope = config['configurable']
        if scope['thread_id'] != self.thread_id or scope.get('checkpoint_ns', ''):
            raise ValueError('checkpoint scope mismatch')
        return scope

    def get_tuple(self, config):
        scope = self.scope(config)
        with Session(self.engine) as db:
            query = select(DesignCheckpoint).where(DesignCheckpoint.thread_id == self.thread_id,
                DesignCheckpoint.namespace == '')
            if scope.get('checkpoint_id'):
                query = query.where(DesignCheckpoint.checkpoint_id == scope['checkpoint_id'])
            row = db.scalar(query.order_by(DesignCheckpoint.checkpoint_id.desc()).limit(1))
            if row is None:
                return None
            writes = db.scalars(select(DesignWrite).where(DesignWrite.thread_id == self.thread_id,
                DesignWrite.namespace == '', DesignWrite.checkpoint_id == row.checkpoint_id).order_by(DesignWrite.task_id, DesignWrite.index))
            cfg = lambda key: {'configurable': {'thread_id': self.thread_id, 'checkpoint_ns': '', 'checkpoint_id': key}}
            return CheckpointTuple(config=cfg(row.checkpoint_id),
                checkpoint=self.serde.loads_typed((row.kind, row.content)),
                metadata=self.serde.loads_typed((row.metadata_kind, row.metadata_content)),
                parent_config=cfg(row.parent_id) if row.parent_id else None,
                pending_writes=[(w.task_id, w.channel, self.serde.loads_typed((w.kind, w.content))) for w in writes])

    def put(self, config, checkpoint, metadata, new_versions):
        scope = self.scope(config)
        kind, content = self.serde.dumps_typed(checkpoint)
        mkind, mcontent = self.serde.dumps_typed(metadata)
        with Session(self.engine) as db, db.begin():
            db.merge(DesignCheckpoint(thread_id=self.thread_id, namespace='', checkpoint_id=checkpoint['id'],
                parent_id=scope.get('checkpoint_id'), kind=kind, content=content,
                metadata_kind=mkind, metadata_content=mcontent))
        return {'configurable': {'thread_id': self.thread_id, 'checkpoint_ns': '', 'checkpoint_id': checkpoint['id']}}

    def put_writes(self, config, writes, task_id, task_path=''):
        scope = self.scope(config)
        with Session(self.engine) as db, db.begin():
            for index, (channel, value) in enumerate(writes):
                position = WRITES_IDX_MAP.get(channel, index)
                key = (self.thread_id, '', scope['checkpoint_id'], task_id, position)
                if position >= 0 and db.get(DesignWrite, key) is not None:
                    continue
                kind, content = self.serde.dumps_typed(value)
                db.merge(DesignWrite(thread_id=self.thread_id, namespace='', checkpoint_id=scope['checkpoint_id'],
                    task_id=task_id, index=position, channel=channel, kind=kind, content=content))
