"""Complete-history SQL contract and durable fail-closed qualification result.

The pinned Doris SQL INSERT receipt has no qualified sink-byte counter. Real
runs therefore stop BEFORE history mutation; a diagnostic may exercise the SQL
only on its own disposable tables. No API transports historical business rows.
"""
from datetime import datetime, timezone

from sqlalchemy import DateTime, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from .connector_probe import identifier
from .db import Base


class HistoryBuild(Base):
    __tablename__ = 'incremental_history_builds'
    command_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36))
    phase: Mapped[str] = mapped_column(String(32))
    inputs: Mapped[dict] = mapped_column(JSON)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


def merge_select(database, stable, delta, columns, contract):
    """Doris-side latest-PK merge. Delta wins timestamp ties; no row transport."""
    names = ','.join(identifier(c['name']) for c in columns)
    pk = identifier(contract['binding']['target_primary_key'])
    updated = identifier(contract['binding']['target_updated_at'])
    if any(c['name'] in ('__etl_origin', '__etl_rank') for c in columns):
        raise ValueError('incremental_reserved_column')
    qualified = lambda name: identifier(database) + '.' + identifier(name)
    return ('SELECT ' + names + ' FROM (SELECT ' + names + ',ROW_NUMBER() OVER (PARTITION BY ' + pk +
        ' ORDER BY ' + updated + ' DESC,__etl_origin DESC) AS __etl_rank FROM (SELECT ' + names +
        ',0 AS __etl_origin FROM ' + qualified(stable) + ' UNION ALL SELECT ' + names +
        ',1 AS __etl_origin FROM ' + qualified(delta) + ') AS __etl_union) AS __etl_latest WHERE __etl_rank=1')


def build_history(command_id, run_id, contract, stable, delta, columns, budget, metrics, *, sessions, authorize):
    """Persist the missing proof; never initiate unmetered SQL history writes."""
    inputs = {'contract': contract, 'stable': stable, 'delta': delta,
        'columns': columns, 'budget': budget, 'delta_metrics': metrics,
        'metering_contract': contract['metering']}
    authorize()
    with sessions.begin() as db:
        row = db.get(HistoryBuild, command_id)
        if row and row.inputs != inputs:
            raise ValueError('incremental_history_originals_changed')
        if row is None:
            row = HistoryBuild(command_id=command_id, run_id=run_id, phase='unqualified', inputs=inputs,
                reason='incremental_history_sink_bytes_unqualified',
                result={'history_mutation_started': False, 'sink_bytes': None, 'byte_kind': 'unknown',
                    'publication_eligible': False}, updated_at=datetime.now(timezone.utc))
            db.add(row)
        return {'phase': row.phase, 'reason': row.reason, 'result': row.result}
