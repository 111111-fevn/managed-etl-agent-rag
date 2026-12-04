"""Finite incremental state. Only confirmed publication may advance this row.

Canonical state references are managed physical identities, never business rows.
The source contract deliberately supports UTC epoch microseconds in BIGINT only.
"""
from copy import deepcopy
from datetime import datetime

from sqlalchemy import DateTime, Integer, JSON, String, select
from sqlalchemy.orm import Mapped, mapped_column

from .connector_policy import fingerprint
from .db import Base

VERSION = 'etl-incremental-epoch-us-v1'


class Watermark(Base):
    __tablename__ = 'incremental_watermarks'
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    project_id: Mapped[str] = mapped_column(String(36), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    binding: Mapped[dict] = mapped_column(JSON)
    cursor: Mapped[dict] = mapped_column(JSON)
    canonical_source: Mapped[dict] = mapped_column(JSON)
    dimension_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    snapshot_id: Mapped[str] = mapped_column(String(36))
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


def state_view(row):
    if row is None:
        return None
    return {name: deepcopy(getattr(row, name)) for name in ('revision', 'cursor', 'canonical_source',
        'dimension_state', 'snapshot_id')}


def freeze_incremental(db, tenant_id, project_id, plan, source, target):
    from .studio_plan import column_type
    config = plan.get('incremental')
    if plan.get('mode', 'bounded_full') != 'bounded_incremental':
        if plan.get('current_dimension'):
            raise ValueError('current_dimension_requires_incremental')
        if config is not None:
            raise ValueError('incremental_configuration_requires_incremental_mode')
        return None
    if not config:
        raise ValueError('incremental_configuration_required')
    columns = {c['name']: c for c in source[2]['columns']}
    primary = [c['name'] for c in columns.values() if c.get('key') == 'PRI']
    updated = config['updated_at']
    if (len(primary) != 1 or column_type(columns[primary[0]]['type'])[0] != 'integer'
            or columns[primary[0]]['nullable'] is not False):
        raise ValueError('incremental_single_integer_primary_key_required')
    if (updated not in columns or columns[updated]['type'].lower().strip() != 'bigint'
            or columns[updated]['nullable'] is not False or updated == primary[0]):
        raise ValueError('incremental_nonnull_bigint_epoch_us_required')
    mappings = {m['source']: m['target'] for m in plan['mappings']}
    if any(name not in mappings for name in (primary[0], updated)):
        raise ValueError('incremental_key_and_timestamp_must_be_mapped')
    targets = {c['name']: c for c in target[2]['columns']}
    if set(targets) & {'__etl_origin', '__etl_rank'}:
        raise ValueError('incremental_reserved_column')
    if any(step.get('field') in (primary[0], updated, mappings[primary[0]], mappings[updated])
           for step in plan.get('cleaning', [])):
        raise ValueError('incremental_identity_cleaning_unsupported')
    if any(targets[mappings[name]]['nullable'] is not False for name in (primary[0], updated)):
        raise ValueError('incremental_target_identity_must_be_nonnull')
    identity = {'tenant_id': tenant_id, 'project_id': project_id,
        'source_connection_id': source[0].id, 'source_table': source[2]['name'],
        'target_connection_id': target[0].id, 'target_table': target[2]['name']}
    key = fingerprint(identity)
    binding = {'identity': identity, 'primary_key': primary[0], 'updated_at': updated,
        'target_primary_key': mappings[primary[0]], 'target_updated_at': mappings[updated],
        'encoding': config['encoding'], 'mappings': plan['mappings']}
    if plan.get('current_dimension'):
        binding['current_dimension'] = {k: deepcopy(plan['current_dimension'][k]) for k in
            ('table', 'primary_key', 'foreign_key', 'updated_at', 'mappings')}
    row = db.get(Watermark, key)
    if row is not None and row.binding != binding:
        raise ValueError('incremental_canonical_binding_changed')
    before = state_view(row)
    upper = config['upper']
    if before and tuple(upper[k] for k in ('updated_at_us', 'primary_key')) < tuple(
            before['cursor'][k] for k in ('updated_at_us', 'primary_key')):
        raise ValueError('incremental_upper_before_confirmed_watermark')
    from .current_dimension import freeze_dimension
    dimension = freeze_dimension(plan, source[1].content['tables'], before)
    return {'version': VERSION, 'key': key, 'binding': binding, 'before': before,
        **({'dimension': dimension} if dimension else {}),
        'lower_updated_at_us': max(0, (before['cursor']['updated_at_us'] if before else 0) - config['lookback_us']),
        'upper': upper, 'lookback_us': config['lookback_us'], 'merge': 'complete_history_pk_latest_v1',
        'late_policy': 'inclusive_lookback_latest_timestamp_delta_wins_ties',
        'deletions': 'unsupported', 'dimension_contract': ('current_user_same_mysql_v1' if dimension else 'managed_reference_reserved_v1'),
        'metering': {'source_read': 'bounded_source_delta', 'evaluated': 'deduplicated_delta',
            'full_history_rows': 'independent_complete_shadow_output',
            'sink_rows': 'delta_valid_plus_delta_rejected_plus_full_history',
            'sink_bytes': 'all_original_delta_receipts_plus_measured_history_accepted_bytes',
            'amplification': 'all_sink_rows_divided_by_bounded_source_delta',
            'limits': 'same_approved_budget_no_silent_expansion'}}


def query_bounds(contract):
    from .connector_probe import identifier
    binding, upper = contract['binding'], contract['upper']
    timestamp, primary = identifier(binding['updated_at']), identifier(binding['primary_key'])
    return (' WHERE ' + timestamp + '>=' + str(contract['lower_updated_at_us']) + ' AND (' + timestamp + '<' +
        str(upper['updated_at_us']) + ' OR (' + timestamp + '=' + str(upper['updated_at_us']) + ' AND ' +
        primary + '<=' + str(upper['primary_key']) + ')) ORDER BY ' + timestamp + ',' + primary)


def confirm_watermark(db, contract, snapshot_id, canonical_source, now):
    """Caller holds target ownership; insert/update joins publication's PG txn."""
    row = db.scalar(select(Watermark).where(Watermark.key == contract['key']).with_for_update())
    if state_view(row) != contract['before']:
        raise ValueError('incremental_watermark_changed')
    if row is None:
        identity = contract['binding']['identity']
        row = Watermark(key=contract['key'], tenant_id=identity['tenant_id'], project_id=identity['project_id'],
            revision=0, binding=contract['binding'])
        db.add(row)
    row.revision += 1
    row.cursor = deepcopy(contract['upper'])
    row.canonical_source = deepcopy(canonical_source)
    dimension = contract.get('dimension')
    row.dimension_state = ({'binding': deepcopy(dimension['binding']), 'cursor': deepcopy(dimension['upper']),
        'semantics': dimension['semantics'], 'canonical_source': deepcopy(canonical_source),
        'snapshot_id': snapshot_id} if dimension else
        deepcopy(contract['before']['dimension_state']) if contract['before'] else None)
    row.snapshot_id, row.confirmed_at = snapshot_id, now
    return state_view(row)


def restore_snapshot_state(db, incremental, now):
    """#27 calls only after confirming reverse swap, inside its target-owned txn.

    Snapshot incremental.before is the complete previous control state; after is
    the current state required for compare-and-restore. None before means delete
    the first publication's watermark. Physical object references remain exact.
    """
    row = db.scalar(select(Watermark).where(Watermark.key == incremental['key']).with_for_update())
    if state_view(row) != incremental['after']:
        raise ValueError('incremental_rollback_state_changed')
    before = incremental['before']
    if before is None:
        db.delete(row)
        return None
    for name in ('revision', 'cursor', 'canonical_source', 'dimension_state', 'snapshot_id'):
        setattr(row, name, deepcopy(before[name]))
    row.confirmed_at = now
    return state_view(row)


def incremental_view(db, command):
    if command is None:
        return None
    from .preparations import Preparation
    from .execution import ExecutionRun
    run = db.get(ExecutionRun, command.run_id)
    prep = db.get(Preparation, run.preparation_id) if run else None
    contract = prep.frozen['execution_facts'].get('incremental_contract') if prep else None
    if not contract:
        return None
    from .incremental_history import HistoryBuild
    history = db.get(HistoryBuild, command.id)
    from .quality_runtime import QualityRun
    quality = db.get(QualityRun, command.run_id)
    report = quality.report if quality else None
    dimension = contract.get('dimension')
    return {'contract': contract, 'confirmed': state_view(db.get(Watermark, contract['key'])),
        'current_dimension': ({'semantics': dimension['semantics'], 'changed_user_window': {
            'lower_updated_at_us': dimension['lower_updated_at_us'], 'upper': dimension['upper']},
            'affected_scope': dimension['affected_scope'],
            'candidate_orders_read': report.get('source_read') if report else None,
            'candidate_count_kind': 'orders_delta_union_changed_user_orders_deduplicated_by_order_pk',
            'complete_result_rows': (history.result or {}).get('stream', {}).get('rows') if history else None,
            'evidence': {'quality_run_id': command.run_id, 'history_command_id': command.id}} if dimension else None),
        'history': {'phase': history.phase, 'reason': history.reason, 'result': history.result} if history else None,
        'advance_policy': 'publication_confirmation_transaction_only', 'real_l2_qualified': False}
